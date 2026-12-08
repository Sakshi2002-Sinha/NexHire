import axiosClient from "./axiosClient";

export const listTokens = async () => {
  const { data } = await axiosClient.get("/auth/tokens");
  return data;
};

export const createToken = async ({ name, expiresInDays }) => {
  const { data } = await axiosClient.post("/auth/tokens", { name, expires_in_days: expiresInDays });
  return data;
};

export const revokeToken = async (tokenId) => {
  await axiosClient.post(`/auth/tokens/${tokenId}/revoke`);
};

// The MCP endpoint lives on the API. VITE_API_URL may be relative ("/api" behind nginx),
// so resolve it against the page's origin to get a URL an outside tool can use.
export const mcpUrl = () => new URL(`${axiosClient.defaults.baseURL}/mcp`, window.location.origin).href;
