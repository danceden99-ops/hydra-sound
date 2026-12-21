// Thin fetch wrapper for the Hydra Sound API. Paths are absolute ("/api/...") because
// the API is not served under /v2/.

export class ApiError extends Error {
  constructor(status, detail) {
    super(
      typeof detail === "string"
        ? detail
        : Array.isArray(detail)
          ? detail.map((d) => `${(d.loc || []).slice(1).join(".")}: ${d.msg}`).join("; ")
          : `HTTP ${status}`
    );
    this.status = status;
    this.detail = detail;
  }
}

export async function api(path, { method = "GET", body } = {}) {
  const init = { method, headers: {}, credentials: "same-origin" };
  if (body !== undefined) {
    init.headers["Content-Type"] = "application/json";
    init.body = JSON.stringify(body);
  }
  const res = await fetch(path, init);
  const type = res.headers.get("content-type") || "";
  const data = res.status === 204 ? null : type.includes("json") ? await res.json().catch(() => null) : await res.text();
  if (!res.ok) throw new ApiError(res.status, data && data.detail ? data.detail : data);
  return data;
}

export const get = (path) => api(path);
export const put = (path, body) => api(path, { method: "PUT", body });
export const post = (path, body) => api(path, { method: "POST", body });
export const del = (path) => api(path, { method: "DELETE" });

export const getManifest = () => get("/api/ui/manifest");
export const getConfig = () => get("/api/v2/config");
