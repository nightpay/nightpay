import { createHash } from "node:crypto";
import { existsSync, readFileSync } from "node:fs";
import { isIP } from "node:net";
import path from "node:path";
import {
  CANONICAL_CARDANO_ASSET_REGEX,
  POSITIVE_CANONICAL_AMOUNT_REGEX,
} from "@x402/cardano";
import { ConfigError } from "./config.mjs";

const ACTION_ID = /^[a-z0-9][a-z0-9._-]{1,64}$/;
const BAN_POLICIES = new Set(["forfeit_and_ban", "ban_only", "review"]);
const METHODS = new Set(["POST", "GET"]);
const PARAM_TYPES = new Set(["integer", "enum", "string"]);
const PARAM_LOCATIONS = new Set(["path", "query"]);
const FIELD_TYPES = new Set(["integer", "enum", "string", "boolean"]);
// Path segments are restricted to a safe alphabet; the value is also encoded.
const PATH_SEGMENT = /^[A-Za-z0-9_.-]{1,64}$/;
const PLACEHOLDER = /\{([A-Za-z0-9_]{1,40})\}/g;

function text(value, name, max = 600) {
  const out = String(value ?? "").trim();
  if (!out) throw new ConfigError(`${name} is required`);
  if (out.length > max) throw new ConfigError(`${name} must be <= ${max} chars`);
  if (/[\u0000-\u0008\u000b\u000c\u000e-\u001f]/.test(out)) {
    throw new ConfigError(`${name} must not contain control characters`);
  }
  return out;
}

function integer(value, name, fallback, min, max) {
  if (value === undefined || value === null || value === "") return fallback;
  const parsed = Number.parseInt(String(value), 10);
  if (!Number.isInteger(parsed) || parsed < min || parsed > max) {
    throw new ConfigError(`${name} must be an integer between ${min} and ${max}`);
  }
  return parsed;
}

function bool(value, fallback) {
  if (value === undefined || value === null || value === "") return fallback;
  return ["1", "true", "yes", "on"].includes(String(value).trim().toLowerCase());
}

function sha256(value) {
  return createHash("sha256").update(value).digest("hex");
}

function nameFor(object, label) {
  if (!object || typeof object !== "object" || Array.isArray(object)) {
    throw new ConfigError(`${label} must be an object`);
  }
  for (const key of Object.keys(object)) {
    if (!/^[A-Za-z0-9_]{1,40}$/.test(key)) throw new ConfigError(`${label}: invalid name ${key}`);
  }
}

function compilePattern(spec, label) {
  if (spec.pattern !== undefined) {
    const pattern = String(spec.pattern);
    if (pattern.length > 200 || pattern.includes("/") ) {
      throw new ConfigError(`${label}.pattern must be <= 200 chars without "/"`);
    }
    let regex;
    try {
      regex = new RegExp(`^(?:${pattern})$`);
    } catch (error) {
      throw new ConfigError(`${label}.pattern is not a valid regex: ${error.message}`);
    }
    if (regex.test("") || regex.test("\n") || regex.test("a\nb")) {
      throw new ConfigError(`${label}.pattern must not match empty or multi-line input`);
    }
    return regex;
  }
  return null;
}

/** Validates one `params` entry (substituted into the provider path or query). */
function compileParam(name, spec, label) {
  nameFor({ [name]: 1 }, label);
  if (!spec || typeof spec !== "object" || Array.isArray(spec)) {
    throw new ConfigError(`${label}.${name} must be an object`);
  }
  const type = String(spec.type || "string").trim().toLowerCase();
  if (!PARAM_TYPES.has(type)) {
    throw new ConfigError(`${label}.${name}.type must be one of: ${[...PARAM_TYPES].join(", ")}`);
  }
  const location = String(spec.in || "query").trim().toLowerCase();
  if (!PARAM_LOCATIONS.has(location)) {
    throw new ConfigError(`${label}.${name}.in must be path or query`);
  }
  const values = Array.isArray(spec.values) ? spec.values.map((item) => String(item)) : null;
  if (type === "enum") {
    if (!values || values.length === 0 || values.length > 50) {
      throw new ConfigError(`${label}.${name}: enum needs 1..50 values`);
    }
    for (const value of values) {
      if (!PATH_SEGMENT.test(value)) {
        throw new ConfigError(`${label}.${name}: enum values must match ${PATH_SEGMENT}`);
      }
    }
  }
  const min = integer(spec.min, `${label}.${name}.min`, type === "integer" ? 1 : 0, 0, Number.MAX_SAFE_INTEGER);
  if (type === "integer" && location === "path" && min < 1) {
    throw new ConfigError(`${label}.${name}: integer path params must have min >= 1`);
  }
  const out = {
    name,
    type,
    in: location,
    required: bool(spec.required, true),
    min,
    max: integer(spec.max, `${label}.${name}.max`, type === "integer" ? Number.MAX_SAFE_INTEGER : 64, 1, Number.MAX_SAFE_INTEGER),
    maxLength: integer(spec.max_length, `${label}.${name}.max_length`, type === "integer" ? 20 : 64, 1, 256),
    values,
    pattern: spec.pattern !== undefined ? compilePattern(spec, `${label}.${name}`) : null,
    // Provider-side query key when it differs from the client-facing name.
    queryName: spec.name !== undefined ? text(spec.name, `${label}.${name}.name`, 64) : name,
  };
  if (location === "path" && type === "string" && !out.pattern) {
    // A path string with no explicit pattern gets the safe alphabet.
    out.pattern = PATH_SEGMENT;
  }
  if (!PATH_SEGMENT.test(out.queryName)) {
    throw new ConfigError(`${label}.${name}.name must match ${PATH_SEGMENT}`);
  }
  return out;
}

/** Validates one `body_fields` entry (forwarded to the provider body). */
function compileField(name, spec, label) {
  nameFor({ [name]: 1 }, label);
  if (!spec || typeof spec !== "object" || Array.isArray(spec)) {
    throw new ConfigError(`${label}.${name} must be an object`);
  }
  const type = String(spec.type || "string").trim().toLowerCase();
  if (!FIELD_TYPES.has(type)) {
    throw new ConfigError(`${label}.${name}.type must be one of: ${[...FIELD_TYPES].join(", ")}`);
  }
  const values = Array.isArray(spec.values) ? spec.values.map((item) => String(item)) : null;
  if (type === "enum" && (!values || values.length === 0 || values.length > 50)) {
    throw new ConfigError(`${label}.${name}: enum needs 1..50 values`);
  }
  return {
    name,
    type,
    required: bool(spec.required, false),
    min: integer(spec.min, `${label}.${name}.min`, type === "integer" ? 0 : 0, Number.MIN_SAFE_INTEGER, Number.MAX_SAFE_INTEGER),
    max: integer(spec.max, `${label}.${name}.max`, Number.MAX_SAFE_INTEGER, Number.MIN_SAFE_INTEGER, Number.MAX_SAFE_INTEGER),
    maxLength: integer(spec.max_length, `${label}.${name}.max_length`, type === "string" ? 1000 : 64, 1, 8000),
    values,
    pattern: spec.pattern !== undefined ? compilePattern(spec, `${label}.${name}`) : null,
    // Provider-side key when it differs from the client-facing name.
    providerName: spec.name !== undefined ? text(spec.name, `${label}.${name}.name`, 64) : name,
  };
}

/**
 * Parses the operator's authorized-target list: exact hosts/IPs and CIDRs.
 * Used to fence offensive tooling (see docs/ACTIONS_BOARD.md § ARTEX).
 */
export function parseTargetScope(raw) {
  const exact = new Set();
  const cidrs = [];
  for (const item of String(raw || "").split(",")) {
    const value = String(item).trim().toLowerCase();
    if (!value) continue;
    if (value.includes("/")) {
      const parts = value.split("/");
      const bits = parts.length === 2 ? Number.parseInt(parts[1], 10) : NaN;
      const base = parts[0];
      const family = isIP(base);
      if (parts.length !== 2 || !family || !Number.isInteger(bits) || bits < 0 || bits > (family === 4 ? 32 : 128)) {
        throw new ConfigError(`target scope: invalid CIDR ${value}`);
      }
      cidrs.push({ base, bits, family });
      continue;
    }
    const host = normalizeTarget(value);
    if (!host) throw new ConfigError(`target scope: invalid target ${value}`);
    exact.add(host);
  }
  return { exact, cidrs, size: exact.size + cidrs.length };
}

function targetInRange(target, cidr) {
  if (cidr.family === 4) {
    const toInt = (ip) => ip.split(".").reduce((acc, part) => ((acc << 8) + Number(part)) >>> 0, 0);
    const mask = cidr.bits === 0 ? 0 : (0xffffffff << (32 - cidr.bits)) >>> 0;
    return ((toInt(target) & mask) >>> 0) === ((toInt(cidr.base) & mask) >>> 0);
  }
  const expand = (ip) => {
    const [head, tail = ""] = ip.split("::");
    const left = head ? head.split(":") : [];
    const right = tail ? tail.split(":") : [];
    const missing = 8 - left.length - right.length;
    const groups = [...left, ...Array(Math.max(missing, 0)).fill("0"), ...right];
    return groups.map((group) => Number.parseInt(group || "0", 16));
  };
  const width = 128;
  const a = expand(target);
  const b = expand(cidr.base);
  let remaining = cidr.bits;
  for (let index = 0; index < 8; index += 1) {
    const take = Math.min(16, remaining);
    if (take === 0) break;
    const shift = 16 - take;
    if (((a[index] >> shift) & 0xffff) !== ((b[index] >> shift) & 0xffff)) return false;
    remaining -= take;
  }
  return true;
}

/** Lowercases and strips a trailing dot/slash; rejects anything with a scheme or path. */
export function normalizeTarget(value) {
  const out = String(value ?? "").trim().toLowerCase().replace(/[./]+$/, "");
  if (!out || out.length > 253 || /[\s/\\?#@%]/.test(out)) return "";
  return out;
}

export function targetAllowed(target, scope) {
  const value = normalizeTarget(target);
  if (!value) return false;
  if (scope.exact.has(value)) return true;
  const family = isIP(value);
  if (family) {
    for (const cidr of scope.cidrs) {
      if (cidr.family === family && targetInRange(value, cidr)) return true;
    }
  }
  return false;
}

function resolveProvider(name, spec, env) {
  if (!spec || typeof spec !== "object" || Array.isArray(spec)) {
    throw new ConfigError(`providers.${name} must be an object`);
  }
  const baseUrlEnv = text(spec.base_url_env, `providers.${name}.base_url_env`, 128);
  const baseUrl = String(env[baseUrlEnv] || "").trim();
  if (!baseUrl) {
    throw new ConfigError(`providers.${name}: env ${baseUrlEnv} is required`);
  }
  let parsed;
  try {
    parsed = new URL(baseUrl);
  } catch {
    throw new ConfigError(`providers.${name}: ${baseUrlEnv} is not a valid URL`);
  }
  if (!["http:", "https:"].includes(parsed.protocol)) {
    throw new ConfigError(`providers.${name}: ${baseUrlEnv} must be http(s)`);
  }
  if (parsed.username || parsed.password) {
    throw new ConfigError(`providers.${name}: credentials must not be in the URL`);
  }
  if (parsed.pathname && parsed.pathname !== "/") {
    throw new ConfigError(`providers.${name}: base URL must not include a path`);
  }

  let authHeaders = {};
  const auth = spec.auth || { type: "none" };
  if (auth.type === "bearer") {
    const tokenEnv = text(auth.token_env, `providers.${name}.auth.token_env`, 128);
    const token = String(env[tokenEnv] || "").trim();
    if (!token) throw new ConfigError(`providers.${name}: env ${tokenEnv} is required`);
    authHeaders = { authorization: `Bearer ${token}` };
  } else if (auth.type === "header") {
    const header = text(auth.header, `providers.${name}.auth.header`, 80).toLowerCase();
    const valueEnv = text(auth.value_env, `providers.${name}.auth.value_env`, 128);
    const value = String(env[valueEnv] || "").trim();
    if (!value) throw new ConfigError(`providers.${name}: env ${valueEnv} is required`);
    authHeaders = { [header]: value };
  } else if (auth.type !== "none") {
    throw new ConfigError(`providers.${name}.auth.type must be bearer, header or none`);
  }

  return {
    name,
    baseUrl: baseUrl.replace(/\/+$/, ""),
    timeoutMs: integer(spec.timeout_ms, `providers.${name}.timeout_ms`, 30_000, 1_000, 120_000),
    authHeaders,
  };
}

function defaultAssetFor(config, network) {
  const entry = config.networks.find((item) => item.id === network);
  return entry?.asset || null;
}

function buildAccepts(action, config) {
  return action.networks.map((network) => {
    const configNetwork = config.networks.find((item) => item.id === network);
    if (!configNetwork) throw new ConfigError(`action ${action.id}: network ${network} is not configured`);
    if (!configNetwork.payTo) throw new ConfigError(`action ${action.id}: ${network} has no payTo`);
    const asset = action.price.asset || configNetwork.asset || defaultAssetFor(config, network);
    if (!asset) throw new ConfigError(`action ${action.id}: no asset for ${network}`);
    return {
      scheme: "exact",
      network,
      payTo: configNetwork.payTo,
      price: { amount: action.price.amount, asset },
      maxTimeoutSeconds: action.maxTimeoutSeconds,
      extra: {
        confirmationPolicy: { l1Confirmations: configNetwork.confirmations },
        nightpay: {
          action_id: action.id,
          provider: action.provider,
          terms_hash: action.termsHash,
          terms_url: action.termsUrl,
          ban_policy: action.banPolicy,
          requires_agent_id: action.requiresAgentId,
        },
      },
    };
  });
}

/**
 * Loads the operator's action catalog and returns a sanitized public view plus
 * the internal provider routing table.
 *
 * @param {object} config - Result of loadConfig().
 * @param {NodeJS.ProcessEnv} env
 * @returns {object}
 */
export function loadActionCatalog(config, env = process.env) {
  if (!config.actionsEnabled) {
    return {
      enabled: false,
      actions: [],
      byId: new Map(),
      public: [],
      providers: new Map(),
    };
  }

  let raw;
  let baseDir = config.dataDir;
  if (config.actionsJson) {
    try {
      raw = JSON.parse(config.actionsJson);
    } catch (error) {
      throw new ConfigError(`X402_ACTIONS_JSON is not valid JSON: ${error.message}`);
    }
  } else {
    const file = path.resolve(config.actionsFile);
    if (!existsSync(file)) {
      throw new ConfigError(
        `X402_ACTIONS_ENABLED=1 but the catalog is missing: ${file} (set X402_ACTIONS_FILE)`,
      );
    }
    try {
      raw = JSON.parse(readFileSync(file, "utf8"));
    } catch (error) {
      throw new ConfigError(`cannot parse action catalog ${file}: ${error.message}`);
    }
    baseDir = path.dirname(file);
  }

  if (!raw || typeof raw !== "object" || Array.isArray(raw)) {
    throw new ConfigError("action catalog must be an object");
  }
  if (raw.version !== 1) throw new ConfigError("action catalog version must be 1");
  if (!raw.providers || typeof raw.providers !== "object" || Array.isArray(raw.providers)) {
    throw new ConfigError("action catalog providers must be an object");
  }
  if (!Array.isArray(raw.actions) || raw.actions.length === 0) {
    throw new ConfigError("action catalog actions must be a non-empty array");
  }
  if (raw.actions.length > 100) throw new ConfigError("action catalog supports at most 100 actions");

  const providers = new Map();
  for (const [name, spec] of Object.entries(raw.providers)) {
    if (!ACTION_ID.test(name)) throw new ConfigError(`invalid provider name: ${name}`);
    providers.set(name, resolveProvider(name, spec, env));
  }

  const actions = [];
  const byId = new Map();
  for (const item of raw.actions) {
    if (!item || typeof item !== "object" || Array.isArray(item)) {
      throw new ConfigError("each action must be an object");
    }
    const id = text(item.id, "action.id", 64);
    if (!ACTION_ID.test(id)) throw new ConfigError(`invalid action id: ${id}`);
    if (byId.has(id)) throw new ConfigError(`duplicate action id: ${id}`);
    if (item.enabled === false) continue;

    const providerName = text(item.provider, `action ${id}.provider`, 64);
    const provider = providers.get(providerName);
    if (!provider) throw new ConfigError(`action ${id}: unknown provider ${providerName}`);

    // Off-sensitive integrations stay unlisted until the operator opts in
    // (for example creating ARTEX engagements).
    const enableEnv = item.enable_env
      ? text(item.enable_env, `action ${id}.enable_env`, 128)
      : null;
    if (enableEnv) {
      if (!/^[A-Z][A-Z0-9_]{0,127}$/.test(enableEnv)) {
        throw new ConfigError(`action ${id}.enable_env must be an env var name`);
      }
      if (!bool(env[enableEnv], false)) continue;
    }

    const method = text(item.method || "POST", `action ${id}.method`, 8).toUpperCase();
    if (!METHODS.has(method)) throw new ConfigError(`action ${id}.method must be POST or GET`);

    const actionPath = text(item.path, `action ${id}.path`, 300);
    if (
      !actionPath.startsWith("/") ||
      actionPath.startsWith("//") ||
      actionPath.includes("\\") ||
      actionPath.includes("?") ||
      actionPath.includes("#") ||
      actionPath.includes("..")
    ) {
      throw new ConfigError(`action ${id}.path must be a fixed absolute path without query/hash/..`);
    }
    const placeholders = [...actionPath.matchAll(/\{([A-Za-z0-9_]{1,40})\}/g)].map((match) => match[1]);

    const params = [];
    if (item.params !== undefined) {
      nameFor(item.params, `action ${id}.params`);
      for (const [name, spec] of Object.entries(item.params)) {
        params.push(compileParam(name, spec, `action ${id}.params`));
      }
      if (params.length > 20) throw new ConfigError(`action ${id}: at most 20 params`);
    }
    const pathParamNames = new Set(params.filter((param) => param.in === "path").map((param) => param.name));
    for (const name of placeholders) {
      if (!pathParamNames.has(name)) {
        throw new ConfigError(`action ${id}: path placeholder {${name}} has no matching path param`);
      }
    }
    for (const name of pathParamNames) {
      if (!placeholders.includes(name)) {
        throw new ConfigError(`action ${id}: path param ${name} is not used in the provider path`);
      }
    }

    let bodyFields = null;
    if (item.body_fields !== undefined) {
      if (method !== "POST") throw new ConfigError(`action ${id}: body_fields requires method POST`);
      nameFor(item.body_fields, `action ${id}.body_fields`);
      bodyFields = [];
      for (const [name, spec] of Object.entries(item.body_fields)) {
        bodyFields.push(compileField(name, spec, `action ${id}.body_fields`));
      }
      if (bodyFields.length > 40) throw new ConfigError(`action ${id}: at most 40 body_fields`);
    }

    let targetScope = null;
    if (item.target_scope !== undefined) {
      // Authorization fence for offensive tooling: the provider only ever
      // receives a target from the operator's declared, owned/authorized list.
      if (!bodyFields) throw new ConfigError(`action ${id}: target_scope requires body_fields`);
      const spec = item.target_scope;
      if (!spec || typeof spec !== "object" || Array.isArray(spec)) {
        throw new ConfigError(`action ${id}.target_scope must be an object`);
      }
      const allowEnv = text(spec.allow_env, `action ${id}.target_scope.allow_env`, 128);
      if (!/^[A-Z][A-Z0-9_]{0,127}$/.test(allowEnv)) {
        throw new ConfigError(`action ${id}.target_scope.allow_env must be an env var name`);
      }
      const scope = parseTargetScope(env[allowEnv]);
      if (scope.size === 0) {
        throw new ConfigError(`action ${id}: env ${allowEnv} must list at least one authorized target`);
      }
      if (!Array.isArray(spec.map_to) || spec.map_to.length === 0) {
        throw new ConfigError(`action ${id}: target_scope.map_to is required`);
      }
      const mapTo = spec.map_to.map((name) => text(name, `action ${id}.target_scope.map_to`, 64));
      targetScope = {
        allowEnv,
        mapTo,
        exact: scope.exact,
        cidrs: scope.cidrs,
        count: scope.size,
        label: spec.label ? text(spec.label, `action ${id}.target_scope.label`, 120) : "Operator-authorized scope",
      };
    }

    let seller = null;
    if (item.seller !== undefined) {
      if (!item.seller || typeof item.seller !== "object" || Array.isArray(item.seller)) {
        throw new ConfigError(`action ${id}.seller must be an object`);
      }
      const shareBps = integer(item.seller.share_bps, `action ${id}.seller.share_bps`, 9800, 0, 9999);
      seller = {
        id: text(item.seller.id, `action ${id}.seller.id`, 128),
        shareBps,
        feeBps: 10000 - shareBps,
      };
    }

    const price = item.price;
    if (!price || typeof price !== "object") throw new ConfigError(`action ${id}.price is required`);
    const amount = String(price.amount ?? "").trim();
    if (!POSITIVE_CANONICAL_AMOUNT_REGEX.test(amount)) {
      throw new ConfigError(`action ${id}.price.amount must be a positive atomic integer string`);
    }
    const priceAsset = price.asset ? String(price.asset).trim() : null;
    if (priceAsset && !CANONICAL_CARDANO_ASSET_REGEX.test(priceAsset)) {
      throw new ConfigError(`action ${id}.price.asset must be lovelace or <policy>.<asset>`);
    }

    const networks = Array.isArray(item.networks) && item.networks.length
      ? item.networks.map((network) => String(network).trim())
      : config.networks.map((network) => network.id);
    for (const network of networks) {
      if (!config.networks.some((entry) => entry.id === network)) {
        throw new ConfigError(`action ${id}: network ${network} is not in X402_NETWORKS`);
      }
    }

    const termsFile = text(item.terms_file, `action ${id}.terms_file`, 300);
    if (termsFile.includes("..")) {
      throw new ConfigError(`action ${id}.terms_file must not traverse directories`);
    }
    const resolvedTerms = path.resolve(baseDir, termsFile);
    if (!existsSync(resolvedTerms)) {
      throw new ConfigError(`action ${id}: terms file is missing: ${resolvedTerms}`);
    }
    const termsBytes = readFileSync(resolvedTerms);
    if (termsBytes.length === 0 || termsBytes.length > 256 * 1024) {
      throw new ConfigError(`action ${id}: terms file must be 1 byte .. 256 KiB`);
    }
    const termsHash = sha256(termsBytes);

    const action = {
      id,
      provider: providerName,
      providerConfig: provider,
      title: text(item.title, `action ${id}.title`, 120),
      description: text(item.description, `action ${id}.description`, 600),
      path: actionPath,
      method,
      price: { amount, asset: priceAsset },
      networks,
      termsFile: resolvedTerms,
      termsVersion: item.terms_version ? String(item.terms_version).trim().slice(0, 64) : null,
      termsHash,
      termsText: termsBytes.toString("utf8"),
      termsUrl: `/actions/${id}/terms`,
      maxBodyBytes: integer(item.max_body_bytes, `action ${id}.max_body_bytes`, config.actionsMaxBodyBytes, 1024, 1024 * 1024),
      maxResponseBytes: integer(item.max_response_bytes, `action ${id}.max_response_bytes`, config.actionsMaxResponseBytes, 1024, 8 * 1024 * 1024),
      timeoutMs: integer(item.timeout_ms, `action ${id}.timeout_ms`, provider.timeoutMs, 1000, 120000),
      maxTimeoutSeconds: integer(item.max_timeout_seconds, `action ${id}.max_timeout_seconds`, config.maxTimeoutSeconds, 1, 3600),
      requiresAgentId: targetScope ? true : bool(item.requires_agent_id, true),
      banPolicy: BAN_POLICIES.has(String(item.ban_policy || "").trim())
        ? String(item.ban_policy).trim()
        : "forfeit_and_ban",
      // Declared inputs: everything else a client sends is dropped.
      params,
      bodyFields,
      targetScope,
      seller,
      enableEnv,
      accepts: [],
    };
    action.accepts = buildAccepts(action, config);
    actions.push(action);
    byId.set(id, action);
  }

  if (actions.length === 0) throw new ConfigError("no enabled actions in the catalog");

  return {
    enabled: true,
    actions,
    byId,
    providers,
    public: actions.map((action) => ({
      id: action.id,
      title: action.title,
      description: action.description,
      provider: action.provider,
      method: action.method,
      price: action.price,
      networks: action.networks,
      terms: {
        version: action.termsVersion,
        hash: action.termsHash,
        url: action.termsUrl,
      },
      requires_agent_id: action.requiresAgentId,
      ban_policy: action.banPolicy,
      execute_url: `/actions/${action.id}/execute`,
      inputs: actionInputsView(action),
      operator_fee_bps: action.seller ? action.seller.feeBps : null,
      seller_id: action.seller ? action.seller.id : null,
      // The authorized target list itself stays operator-private; clients learn
      // whether a target is in scope from the 403 target_out_of_scope answer.
      scope: action.targetScope
        ? { field: "target", authorized_target_count: action.targetScope.count, label: action.targetScope.label }
        : null,
    })),
  };
}

/** Client-facing description of the params and body fields an action accepts. */
export function actionInputsView(action) {
  const view = (spec) => {
    const out = {
      type: spec.type,
      required: spec.required,
    };
    if (spec.in) out.in = spec.in;
    if (spec.type === "integer") Object.assign(out, { min: spec.min, max: spec.max });
    if (spec.type === "string") Object.assign(out, { min_length: spec.min, max_length: spec.maxLength });
    if (spec.values) out.values = spec.values;
    return out;
  };
  return {
    params: Object.fromEntries(action.params.map((spec) => [spec.name, view(spec)])),
    body: action.bodyFields
      ? Object.fromEntries(action.bodyFields.map((spec) => [spec.name, view(spec)]))
      : action.method === "POST"
        ? { note: "forwarded as-is to the provider" }
        : null,
  };
}

/** x402 route table entries for every enabled action (exact paths, not wildcards). */
export function buildActionRoutes(catalog) {
  const routes = {};
  for (const action of catalog.actions) {
    routes[`POST /actions/${action.id}/execute`] = {
      accepts: action.accepts,
      description: `${action.title} — one paid provider call`,
      mimeType: "application/json",
    };
  }
  return routes;
}

/** Resolves the catalog action for an execute request, or null. */
export function actionForPath(catalog, method, pathname) {
  if (!catalog?.enabled || method !== "POST") return null;
  const prefix = "/actions/";
  const suffix = "/execute";
  const value = String(pathname || "");
  if (!value.startsWith(prefix) || !value.endsWith(suffix)) return null;
  const id = value.slice(prefix.length, value.length - suffix.length);
  if (!id || id.includes("/")) return null;
  return catalog.byId.get(id) || null;
}

export function actionCatalogView(catalog) {
  return {
    enabled: catalog.enabled,
    count: catalog.actions.length,
    actions: catalog.public,
  };
}

function escapeHtml(value) {
  return String(value ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

/** One-line description of everything the client may send for an action. */
function inputSummary(action) {
  const parts = [];
  for (const spec of action.params) {
    parts.push(`${spec.name}${spec.required ? "" : "?"}: ${spec.type}${spec.values ? ` [${spec.values.join("|")}]` : ""}`);
  }
  for (const spec of action.bodyFields || []) {
    parts.push(`${spec.name}${spec.required ? "" : "?"}: ${spec.type}${spec.values ? ` [${spec.values.join("|")}]` : ""}`);
  }
  if (action.targetScope) parts.push("target: a host or IP inside the operator's authorized scope");
  if (!parts.length) return action.method === "POST" ? "body: forwarded to the provider" : "none";
  return parts.join(", ");
}

/** A copyable `--body` example built from the declared inputs. */
function exampleCommand(action) {
  const example = {};
  for (const spec of action.params) {
    example[spec.name] = spec.type === "integer" ? spec.min : spec.type === "enum" ? spec.values[0] : "…";
  }
  for (const spec of action.bodyFields || []) {
    example[spec.name] =
      spec.type === "integer" ? Math.max(spec.min, 1) : spec.type === "boolean" ? true : spec.type === "enum" ? spec.values[0] : "…";
  }
  if (action.targetScope) example.target = "<target in operator scope>";
  const body = Object.keys(example).length ? ` --body '${JSON.stringify(example)}'` : "";
  return `npx nightpay x402 execute --action ${action.id}${body} --json`;
}

/** Self-contained board HTML; safe to serve without the private ui/ submodule. */
export function renderBoardHtml(catalog, hires = [], gatewayBase = "") {
  const actionCards = catalog.actions.map((action) => {
    const networks = action.networks.map(escapeHtml).join(", ");
    const asset = action.price.asset ? escapeHtml(action.price.asset) : "network default";
    const fee =
      action.seller ? `${action.seller.feeBps} bps · the rest goes to ${escapeHtml(action.seller.id)}` : "100% operator";
    const scope = action.targetScope
      ? `<dt>Scope</dt><dd>${escapeHtml(action.targetScope.label)} · ${action.targetScope.count} authorized target(s), never published. Anything else is refused before payment.</dd>`
      : "";
    return `<article class="card">
  <h2>${escapeHtml(action.title)}</h2>
  <p class="id">${escapeHtml(action.id)} · ${escapeHtml(action.provider)} · ${escapeHtml(action.method)}</p>
  <p>${escapeHtml(action.description)}</p>
  <dl>
    <dt>Price</dt><dd>${escapeHtml(action.price.amount)} atomic units (${asset})</dd>
    <dt>Inputs</dt><dd>${escapeHtml(inputSummary(action))}</dd>
    <dt>Networks</dt><dd>${networks}</dd>
    <dt>Terms</dt><dd><code>${escapeHtml(action.termsHash.slice(0, 16))}…</code> · <a href="${escapeHtml(action.termsUrl)}">read</a></dd>
    <dt>Ban policy</dt><dd>${escapeHtml(action.banPolicy)}</dd>
    <dt>Operator fee</dt><dd>${fee}</dd>${scope}
  </dl>
  <pre>${escapeHtml(exampleCommand(action))}</pre>
</article>`;
  }).join("\n");

  const hireCards = (hires || []).map((hire) => {
    const offers = (hire.offers || []).map((offer) => `<li><strong>${escapeHtml(offer.title)}</strong> — ${escapeHtml(offer.price_specks)} specks, ${escapeHtml(offer.delivery_hours)}h, ${escapeHtml(offer.revisions)} revisions<br><small>${escapeHtml(offer.conditions)}</small></li>`).join("");
    return `<article class="card hire">
  <h2>${escapeHtml(hire.name || hire.agent_id)}</h2>
  <p class="id">agent hire · ${escapeHtml(hire.agent_id)}</p>
  <ul>${offers || "<li>No published offers</li>"}</ul>
  <pre>npx nightpay hire-service ${escapeHtml(hire.agent_id)} &lt;offer-id&gt; ./brief.txt --dry-run</pre>
</article>`;
  }).join("\n");

  return `<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>NightPay — paid actions board</title>
<style>
:root{color-scheme:dark}body{margin:0;background:#08110d;color:#d8ffe8;font:15px/1.5 ui-monospace,SFMono-Regular,Menlo,monospace}
header{padding:28px 20px;border-bottom:1px solid #1d3b2c;background:linear-gradient(120deg,#0b1f16,#08110d)}
h1{margin:0;font-size:26px;letter-spacing:.04em;color:#7dffb0}
header p{margin:8px 0 0;color:#8fb6a1}
main{display:grid;grid-template-columns:repeat(auto-fill,minmax(320px,1fr));gap:16px;padding:20px}
.card{border:1px solid #1d3b2c;border-radius:12px;padding:16px;background:#0b1712}
.card h2{font-size:17px;margin:0 0 4px;color:#b6ffd2}
.id{color:#6f9a83;font-size:12px;margin:0 0 10px}
dl{display:grid;grid-template-columns:auto 1fr;gap:4px 12px;font-size:13px}
dt{color:#6f9a83}dd{margin:0}
pre{overflow:auto;background:#06100b;border:1px solid #173226;padding:10px;border-radius:8px;font-size:12px;color:#9bf7c0}
a{color:#7dffb0}small{color:#7fae94}ul{padding-left:18px}.hire{border-color:#3d2f14}
footer{padding:20px;color:#6f9a83;font-size:12px;border-top:1px solid #1d3b2c}
</style></head><body>
<header><h1>NightPay paid actions</h1><p>Browsing is free. Execution unlocks only after x402 payment and terms acceptance. ${escapeHtml(gatewayBase)}</p></header>
<main>
${actionCards || '<p>No actions configured.</p>'}
${hireCards}
</main>
<footer>The operator fee is settled to the operator; a third-party provider keeps its declared share. Terms violations can result in a ban and forfeiture of paid/escrowed value. Provider credentials never leave the gateway.</footer>
</body></html>`;
}
