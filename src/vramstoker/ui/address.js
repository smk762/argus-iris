// This broker's address, for what the Connect tab gives other machines: the agent command (pair.js) and a service's
// environment (app.js).

export const LOOPBACK = /^(localhost|127\.[\d.]+|\[::1\])$/;

/** This broker's address as another machine would use it, or "" when the page's own address cannot say. */
export function brokerAddress(href, ingress) {
  const here = new URL("../", href);
  if (LOOPBACK.test(here.hostname)) return "";
  if (ingress) return `http://${here.hostname}:8120`; // the add-on's port, not Home Assistant's
  return here.origin + here.pathname.replace(/\/+$/, "");
}
