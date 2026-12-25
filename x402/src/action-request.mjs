import { normalizeTarget, targetAllowed } from "./actions.mjs";

const PLACEHOLDER = /\{([A-Za-z0-9_]{1,40})\}/;
const GLOBAL_PLACEHOLDER = /\{([A-Za-z0-9_]{1,40})\}/g;
const CONTROL_CHARS = /[\u0000-\u0008\u000b\u000c\u000e-\u001f]/;

export class ActionRequestError extends Error {
  constructor(message, code = "invalid_action_request", field = undefined) {
    super(message);
    this.name = "ActionRequestError";
    this.code = code;
    this.field = field;
  }
}

function asObject(body) {
  return body && typeof body === "object" && !Array.isArray(body) ? body : {};
}

/** Validates one client value against a compiled param/field spec. */
export function checkValue(spec, value) {
  const label = `${spec.in === "path" || spec.in === "query" ? "param" : "field"} ${spec.name}`;
  if (value === undefined || value === null || value === "") {
    if (spec.required) throw new ActionRequestError(`${label} is required`, "missing_param", spec.name);
    return undefined;
  }
  switch (spec.type) {
    case "integer": {
      const number =
        typeof value === "number" ? value : /^-?\d+$/.test(String(value)) ? Number(value) : NaN;
      if (!Number.isSafeInteger(number) || number < spec.min || number > spec.max) {
        throw new ActionRequestError(
          `${label} must be an integer between ${spec.min} and ${spec.max}`,
          "invalid_param",
          spec.name,
        );
      }
      return number;
    }
    case "boolean": {
      if (typeof value !== "boolean") {
        throw new ActionRequestError(`${label} must be a boolean`, "invalid_param", spec.name);
      }
      return value;
    }
    case "enum": {
      const text = String(value);
      if (!spec.values.includes(text)) {
        throw new ActionRequestError(
          `${label} must be one of: ${spec.values.join(", ")}`,
          "invalid_param",
          spec.name,
        );
      }
      return text;
    }
    default: {
      const text = typeof value === "string" ? value : typeof value === "number" ? String(value) : null;
      if (text === null) {
        throw new ActionRequestError(`${label} must be a string`, "invalid_param", spec.name);
      }
      if (text.length < spec.min || text.length > spec.maxLength) {
        throw new ActionRequestError(
          `${label} must be ${spec.min}..${spec.maxLength} characters`,
          "invalid_param",
          spec.name,
        );
      }
      if (CONTROL_CHARS.test(text)) {
        throw new ActionRequestError(`${label} must not contain control characters`, "invalid_param", spec.name);
      }
      if (spec.pattern && !spec.pattern.test(text)) {
        throw new ActionRequestError(`${label} has an invalid format`, "invalid_param", spec.name);
      }
      return text;
    }
  }
}

/**
 * Validates the client's JSON body against the action's declared inputs and
 * composes the exact provider request. Only declared params and fields reach
 * the provider; everything else the client sent is dropped.
 *
 * @param {object} action - Compiled catalog action.
 * @param {unknown} body - Parsed client JSON body.
 * @returns {{ url: URL, providerBody?: object, rawBody?: Buffer }}
 */
export function buildProviderRequest(action, body) {
  const input = asObject(body);
  const pathParams = new Map();
  const query = new URLSearchParams();
  for (const param of action.params) {
    const value = checkValue(param, input[param.name]);
    if (value === undefined) continue;
    if (param.in === "path") {
      pathParams.set(param.name, encodeURIComponent(String(value)));
    } else {
      query.set(param.queryName, String(value));
    }
  }

  let pathname = action.path.replace(GLOBAL_PLACEHOLDER, (match, name) => {
    if (!pathParams.has(name)) {
      throw new ActionRequestError(`param ${name} is required`, "missing_param", name);
    }
    return pathParams.get(name);
  });
  // Drop the leading empty element produced by the absolute path's first slash.
  const segments = pathname.split("/").slice(1);
  if (
    PLACEHOLDER.test(pathname) ||
    pathname.includes("{") ||
    pathname.includes("}") ||
    segments.some(
      (segment) =>
        segment === "" ||
        segment === "." ||
        segment === ".." ||
        /%2e|%2f|%5c|%00/i.test(segment),
    )
  ) {
    throw new ActionRequestError("action path could not be resolved safely");
  }
  const url = new URL(pathname, action.providerConfig.baseUrl);
  const queryString = query.toString();
  if (queryString) url.search = queryString;

  if (action.method !== "POST") {
    return { url };
  }
  if (!action.bodyFields) {
    // Legacy passthrough: the catalog declared no field allowlist.
    return { url, providerBody: input, passthrough: true };
  }

  const providerBody = {};
  for (const field of action.bodyFields) {
    const value = checkValue(field, input[field.name]);
    if (value !== undefined) providerBody[field.providerName] = value;
  }
  if (action.targetScope) {
    // The provider only ever receives a target the operator declared as
    // owned or authorized; free text never picks the target.
    const raw = String(input.target ?? "").trim();
    if (!raw) throw new ActionRequestError("target is required", "target_required", "target");
    const target = normalizeTarget(raw);
    if (!target) {
      throw new ActionRequestError("target must be a host name or IP address", "target_invalid", "target");
    }
    if (!targetAllowed(target, action.targetScope)) {
      throw new ActionRequestError(
        "target is outside the operator's authorized scope",
        "target_out_of_scope",
        "target",
      );
    }
    for (const providerName of action.targetScope.mapTo) providerBody[providerName] = target;
  }
  return { url, providerBody };
}

/** True when the body passes the action's input contract (used before any 402). */
export function validateActionRequest(action, body) {
  try {
    buildProviderRequest(action, body);
    return { ok: true };
  } catch (error) {
    if (error instanceof ActionRequestError) {
      return { ok: false, code: error.code, message: error.message, field: error.field };
    }
    return { ok: false, code: "invalid_action_request", message: "request could not be validated" };
  }
}
