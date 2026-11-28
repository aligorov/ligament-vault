"use strict";

const status = document.getElementById("docs-status");
const search = document.getElementById("docs-search");
const methodFilter = document.getElementById("docs-method");
const count = document.getElementById("docs-count");
const nav = document.getElementById("docs-nav");
const content = document.getElementById("docs-content");
const empty = document.getElementById("docs-empty");
const retry = document.getElementById("docs-retry");
const login = document.getElementById("docs-login");

let spec;
let operations = [];
let selected;
let pending;

function element(tag, text, className) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

function statusMessage(text, tone = "", showLogin = false, showRetry = false) {
  status.textContent = text;
  status.className = ["doc-status", tone].filter(Boolean).join(" ");
  login.hidden = !showLogin;
  retry.hidden = !showRetry;
}

function resolve(node) {
  if (!node?.$ref?.startsWith("#/")) return node;
  const reference = node.$ref.slice(2).split("/").map(part => part.replace(/~1/g, "/").replace(/~0/g, "~"));
  return reference.reduce((branch, part) => branch?.[part], spec);
}

function json(value) {
  return JSON.stringify(value, null, 2);
}

function sample(schema, depth = 0) {
  const resolved = resolve(schema);
  if (!resolved || depth > 6) return null;
  if ("example" in resolved) return resolved.example;
  if (resolved.examples?.length) return resolved.examples[0];
  if ("default" in resolved) return resolved.default;
  if ("const" in resolved) return resolved.const;
  if (resolved.enum?.length) return resolved.enum[0];
  if (resolved.oneOf?.length || resolved.anyOf?.length) {
    return sample((resolved.oneOf || resolved.anyOf)[0], depth + 1);
  }
  if (resolved.type === "object" || resolved.properties) {
    return Object.fromEntries((resolved.required || []).map(name =>
      [name, sample(resolved.properties?.[name], depth + 1)]));
  }
  if (resolved.type === "array") return [];
  if (resolved.type === "integer" || resolved.type === "number") return resolved.minimum ?? 0;
  if (resolved.type === "boolean") return false;
  return "";
}

function methodBadge(method) {
  return element("span", method.toUpperCase(), "method-badge method-" + method);
}

function visibleOperations() {
  const words = search.value.trim().toLocaleLowerCase().split(/\s+/).filter(Boolean);
  return operations.filter(op => (!methodFilter.value || op.method === methodFilter.value) &&
    words.every(word => op.searchText.includes(word)));
}

function renderNavigation(visible) {
  const grouped = new Map();
  for (const op of visible) {
    if (!grouped.has(op.group)) grouped.set(op.group, []);
    grouped.get(op.group).push(op);
  }
  const groups = [];
  for (const [label, members] of grouped) {
    const group = element("section", undefined, "operation-group");
    group.append(element("h2", label, "group-label"));
    for (const op of members) {
      const button = element("button", undefined, "operation-link");
      button.type = "button";
      if (op === selected) button.setAttribute("aria-current", "true");
      const labels = element("span");
      labels.append(element("span", op.definition.summary || op.path, "operation-label"),
        element("code", op.path, "operation-path"));
      button.append(methodBadge(op.method), labels);
      button.addEventListener("click", () => {
        if (selected !== op) {
          history.pushState(null, "", "#" + op.id);
          selectOperation(op);
          renderNavigation(visibleOperations());
        }
        content.focus();
      });
      group.append(button);
    }
    groups.push(group);
  }
  nav.replaceChildren(...groups);
  count.textContent = String(visible.length);
  empty.hidden = visible.length > 0;
}

function section(title) {
  const container = element("section", undefined, "doc-section");
  container.append(element("h3", title));
  return container;
}

function schemaDetails(schema) {
  const details = element("details", undefined, "response-details");
  details.append(element("summary", "Схема JSON"), element("pre", json(resolve(schema)), "doc-code"));
  return details;
}

function docsResponseList(definition) {
  const wrapper = section("Возможные ответы");
  for (const [code, node] of Object.entries(definition.responses || {})) {
    const response = resolve(node);
    if (!response) continue;
    const details = element("details", undefined, "response-details");
    const title = code + " · " + (response.description || "Ответ");
    details.append(element("summary", title));
    const schema = response.content?.["application/json"]?.schema;
    if (schema) details.append(element("pre", json(resolve(schema)), "doc-code"));
    wrapper.append(details);
  }
  return wrapper;
}

function makeParamField(parameter, index) {
  const schema = resolve(parameter.schema) || {};
  const wrapper = element("div", undefined, "param-field");
  const inputId = "doc-param-" + index;
  const label = element("label", parameter.name, "param-name");
  label.htmlFor = inputId;
  const kind = { query: "строка запроса", path: "путь" }[parameter.in];
  label.append(element("span", parameter.required ? "обязательно · " + kind : kind, "field-meta"));

  let input;
  if (schema.enum || schema.type === "boolean") {
    input = element("select");
    if (!parameter.required) input.append(new Option("Не задано", ""));
    for (const value of schema.enum || [true, false]) input.append(new Option(String(value), String(value)));
    if ("default" in schema) input.value = String(schema.default);
  } else {
    input = element("input");
    input.type = schema.type === "integer" || schema.type === "number" ? "number" : "text";
    if (input.type === "number") {
      input.step = schema.type === "integer" ? "1" : "any";
      if ("minimum" in schema) input.min = String(schema.minimum);
      if ("maximum" in schema) input.max = String(schema.maximum);
    } else {
      if (schema.pattern) input.pattern = schema.pattern;
      if ("maxLength" in schema) input.maxLength = schema.maxLength;
    }
    if ("default" in schema) input.placeholder = String(schema.default);
    else if (schema.examples?.length) input.placeholder = String(schema.examples[0]);
  }
  input.id = inputId;
  input.required = Boolean(parameter.required);
  input.autocomplete = "off";
  wrapper.append(label, input);
  if (parameter.description) {
    const help = element("span", parameter.description, "field-help");
    help.id = inputId + "-help";
    input.setAttribute("aria-describedby", help.id);
    wrapper.append(help);
  }
  return { wrapper, input, parameter };
}

function buildUrl(operation, params) {
  let path = operation.path;
  const query = new URLSearchParams();
  for (const { input, parameter } of params) {
    const value = input.value.trim();
    if (parameter.in === "path") {
      if (!value || value === "." || value === "..") throw new Error("Укажите параметр пути " + parameter.name + ".");
      path = path.replace("{" + parameter.name + "}", encodeURIComponent(value));
    } else if (parameter.in === "query" && value !== "") {
      query.append(parameter.name, value);
    }
  }
  if (path.includes("{") || !path.startsWith("/api/v1/")) throw new Error("Путь запроса не поддерживается.");
  const url = new URL(path, location.origin);
  if (url.origin !== location.origin || !url.pathname.startsWith("/api/v1/")) {
    throw new Error("Запрос должен обращаться к API текущей панели.");
  }
  url.search = query.toString();
  return url;
}

function actionButton(label, className = "") {
  const control = element("button", label, ["doc-button", className].filter(Boolean).join(" "));
  control.type = "button";
  return control;
}

async function csrfToken(signal) {
  const response = await fetch("/api/v1/auth/session", { credentials: "same-origin", signal });
  if (response.status === 401 || response.status === 403) {
    login.hidden = false;
    throw new Error("Сеанс завершился. Войдите в панель и откройте документацию снова.");
  }
  if (!response.ok) throw new Error("Состояние сеанса недоступно (HTTP " + response.status + ").");
  const session = await response.json();
  if (!session.authenticated || typeof session.csrf !== "string" || !session.csrf) {
    login.hidden = false;
    throw new Error("Не удалось подтвердить текущий сеанс панели.");
  }
  return session.csrf;
}

function responsePreview(raw, pathname) {
  try {
    return JSON.stringify(JSON.parse(raw), (key, value) =>
      (pathname.startsWith("/api/v1/auth/") && key === "csrf") ? "[скрыто]" : value, 2);
  } catch {
    return raw;
  }
}

function renderRequest(op) {
  const wrapper = section("Параметры и запуск");
  const form = element("form");
  const parameters = [...(op.pathDefinition.parameters || []), ...(op.definition.parameters || [])]
    .map(resolve).filter(parameter => parameter && ["path", "query"].includes(parameter.in));
  const fields = parameters.map(makeParamField);
  if (fields.length) {
    const grid = element("div", undefined, "param-grid");
    grid.append(...fields.map(field => field.wrapper));
    form.append(grid);
  }

  const bodyContent = resolve(op.definition.requestBody)?.content?.["application/json"];
  let bodyInput;
  if (bodyContent) {
    const title = element("h3", "Тело запроса");
    const label = element("label", "JSON", "sr-only");
    label.htmlFor = "docs-request-body";
    bodyInput = element("textarea", undefined, "doc-textarea");
    bodyInput.id = "docs-request-body";
    bodyInput.spellcheck = false;
    bodyInput.autocomplete = "off";
    bodyInput.value = json(bodyContent.example ?? sample(bodyContent.schema));
    form.append(title, label, bodyInput, schemaDetails(bodyContent.schema));
  } else if (!fields.length) {
    form.append(element("p", "Параметры не требуются.", "doc-notice"));
  }

  const actions = element("div", undefined, "doc-actions");
  const execute = actionButton("Выполнить запрос", "primary");
  execute.type = "submit";
  actions.append(execute);
  form.append(actions);
  wrapper.append(form);

  const protectedWrite = op.method === "post" && !["login", "logout"].includes(op.id);
  if (protectedWrite) {
    wrapper.append(element("p", "Запрос может изменить данные кластера. Перед отправкой панель попросит подтверждение.", "doc-notice"));
  }

  const output = element("section", undefined, "response-card");
  output.hidden = true;
  const outputTitle = element("h3", "Ответ сервера", "response-heading");
  const responseStatus = element("p", undefined, "doc-status");
  responseStatus.setAttribute("role", "status");
  const responseBody = element("pre", undefined, "doc-output");
  responseBody.tabIndex = 0;
  output.append(outputTitle, responseStatus, responseBody);

  form.addEventListener("submit", async event => {
    event.preventDefault();
    if (execute.disabled) return;
    output.hidden = false;
    responseStatus.className = "doc-status";
    responseBody.textContent = "";
    let url;
    let body;
    try {
      url = buildUrl(op, fields);
      if (bodyInput) {
        const parsed = JSON.parse(bodyInput.value);
        if (parsed === null || typeof parsed !== "object" || Array.isArray(parsed)) {
          throw new Error("Тело запроса должно быть JSON-объектом.");
        }
        body = JSON.stringify(parsed);
      }
    } catch (error) {
      responseStatus.textContent = error instanceof SyntaxError ? "Проверьте синтаксис JSON в теле запроса." : error.message;
      responseStatus.className = "doc-status fail";
      return;
    }
    if (protectedWrite && !window.confirm("Отправить POST " + url.pathname + " в текущий кластер?")) {
      responseStatus.textContent = "Отправка отменена.";
      return;
    }
    const controller = new AbortController();
    pending = controller;
    execute.disabled = true;
    responseStatus.textContent = "Выполняем запрос…";
    const timer = setTimeout(() => controller.abort(), 45000);
    try {
      const headers = { Accept: "application/json" };
      if (body !== undefined) headers["Content-Type"] = "application/json";
      if (protectedWrite) headers["X-CSRF-Token"] = await csrfToken(controller.signal);
      const response = await fetch(url, {
        method: op.method.toUpperCase(),
        credentials: "same-origin",
        redirect: "error",
        headers,
        body,
        signal: controller.signal,
      });
      const raw = await response.text();
      responseStatus.textContent = ("HTTP " + response.status + " " + response.statusText).trim();
      responseStatus.className = "doc-status " + (response.ok ? "good" : "fail");
      responseBody.textContent = raw ? responsePreview(raw, url.pathname) : "Тело ответа отсутствует.";
      if (response.status === 401 && op.id !== "login") login.hidden = false;
      if (response.ok && op.id === "logout") {
        statusMessage("Сеанс завершён. Для новых запросов войдите снова.", "", true);
      } else if (response.ok && op.id === "login") {
        bodyInput.value = json(sample(bodyContent.schema));
        statusMessage("Сеанс панели активен.", "good");
      }
    } catch (error) {
      responseStatus.className = "doc-status fail";
      if (controller.signal.aborted) {
        responseStatus.textContent = op.method === "post"
          ? "Ответ не получен. Перед повтором проверьте результат предыдущего запроса."
          : "Сервер не ответил вовремя. Повторите запрос.";
      } else {
        responseStatus.textContent = error.message || "Не удалось получить ответ.";
      }
    } finally {
      clearTimeout(timer);
      execute.disabled = false;
      if (pending === controller) pending = null;
    }
  });

  return [wrapper, output];
}

function selectOperation(op) {
  if (selected === op) return;
  pending?.abort();
  pending = null;
  selected = op;
  if (!op) {
    content.replaceChildren(element("p", "Выберите подходящий запрос из списка.", "docs-empty"));
    return;
  }
  const heading = element("header", undefined, "endpoint-header");
  heading.append(methodBadge(op.method), element("code", op.path, "operation-path"),
    element("h2", op.definition.summary || op.path, "endpoint-summary"));
  const elements = [heading];
  if (op.definition.description) elements.push(element("p", op.definition.description, "endpoint-description"));
  elements.push(...renderRequest(op), docsResponseList(op.definition));
  content.replaceChildren(...elements);
}

function renderIndex(useHash = false) {
  if (!spec) return;
  const visible = visibleOperations();
  const fromHash = useHash ? visible.find(op => "#" + op.id === location.hash) : null;
  selectOperation(fromHash || (visible.includes(selected) ? selected : visible[0]));
  renderNavigation(visible);
}

async function loadDocs() {
  statusMessage("Загружаем документацию…");
  try {
    const response = await fetch("/api/v1/openapi.json", {
      credentials: "same-origin",
      signal: AbortSignal.timeout(12000),
    });
    if (response.status === 401 || response.status === 403) {
      statusMessage("Войдите в панель, чтобы открыть документацию API.", "", true, true);
      return;
    }
    if (!response.ok) throw new Error("HTTP " + response.status);
    const documentSpec = await response.json();
    if (!documentSpec?.paths || !documentSpec.openapi) throw new Error("Пустое описание");
    const found = [];
    for (const [path, pathDefinition] of Object.entries(documentSpec.paths)) {
      if (!/^\/api\/v1\/[A-Za-z0-9_./{}-]+$/.test(path)) continue;
      for (const method of ["get", "post"]) {
        const definition = pathDefinition[method];
        if (!definition?.operationId) continue;
        const group = definition.tags?.[0] || "Остальные";
        const searchText = [method, path, group, definition.summary, definition.description, definition.operationId]
          .filter(Boolean).join(" ").toLocaleLowerCase();
        found.push({ id: definition.operationId, path, pathDefinition, method, definition, group, searchText });
      }
    }
    if (!found.length) throw new Error("Список запросов пуст");
    spec = documentSpec;
    operations = found;
    statusMessage("OpenAPI " + spec.openapi + " · " + operations.length + " запросов", "good");
    renderIndex(true);
  } catch {
    statusMessage("Не удалось загрузить документацию. Повторите попытку.", "fail", false, true);
  }
}

document.getElementById("docs-search-form").addEventListener("submit", event => event.preventDefault());
search.addEventListener("input", () => renderIndex());
methodFilter.addEventListener("change", () => renderIndex());
retry.addEventListener("click", loadDocs);
window.addEventListener("hashchange", () => renderIndex(true));
window.addEventListener("popstate", () => renderIndex(true));
loadDocs();
