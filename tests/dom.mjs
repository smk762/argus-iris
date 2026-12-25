// A small DOM for running the dashboard's app.js under node, for tests/test_ui_dom.py (#202). It holds only what app.js
// and token.js use, and throws on a selector it cannot read, so a test never passes on a query that matched nothing by
// accident. It does no layout and no CSS: what a person sees is Bombadil's and a browser's job (tests/bombadil/).
//
// stdin: {page, app, modules, routes, session, script}. `page` is index.html as a tree (parsed by the test), `app` the file URL
// of app.js, `modules` the other page modules to load after it, `routes` maps a path to its JSON body, and `script` is the body of an async function run after boot. Its
// return value is printed as JSON.

import { readFileSync } from "node:fs";

const spec = JSON.parse(readFileSync(0, "utf8"));

const camel = (s) => s.replace(/-(\w)/g, (_, c) => c.toUpperCase());
const dashed = (s) => s.replace(/[A-Z]/g, (c) => `-${c.toLowerCase()}`);

const VOID = new Set(["area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"]);
const RAW_CLOSE = {
  script: /<\/script\s*>/gi,
  style: /<\/style\s*>/gi,
  textarea: /<\/textarea\s*>/gi,
  title: /<\/title\s*>/gi,
};
const RAW_TEXT = new Set(Object.keys(RAW_CLOSE));
const ENTITIES = {
  amp: "&", lt: "<", gt: ">", quot: '"', apos: "'", nbsp: "\u00a0",
  middot: "\u00b7", rarr: "\u2192", ndash: "\u2013", mdash: "\u2014", hellip: "\u2026",
};
const AUTO_CLOSE = {
  td: new Set(["td", "th", "tr", "tbody", "thead", "tfoot"]),
  th: new Set(["td", "th", "tr", "tbody", "thead", "tfoot"]),
  tr: new Set(["tr", "tbody", "thead", "tfoot"]),
  thead: new Set(["tbody", "tfoot"]),
  tbody: new Set(["tbody", "tfoot"]),
  tfoot: new Set(["tbody"]),
  li: new Set(["li"]),
  option: new Set(["option", "optgroup"]),
  optgroup: new Set(["optgroup"]),
  p: new Set(["p", "div", "table", "ul", "ol", "pre", "blockquote", "hr", "section", "article", "header", "footer"]),
};

function decodeHTML(s) {
  return s.replace(/&(?:#(\d+)|#x([\da-f]+)|([a-z\d]+));/gi, (all, dec, hex, named) => {
    if (dec || hex) {
      const cp = dec ? Number(dec) : parseInt(hex, 16);
      return cp === 0 || (cp >= 0xd800 && cp <= 0xdfff) || cp > 0x10ffff ? "\ufffd" : String.fromCodePoint(cp);
    }
    const key = Object.hasOwn(ENTITIES, named) ? named : named.toLowerCase();
    return Object.hasOwn(ENTITIES, key) ? ENTITIES[key] : all;
  });
}

const escapeText = (s) => s.replace(/&/g, "&amp;").replace(/\u00a0/g, "&nbsp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
const escapeAttr = (s) => s.replace(/&/g, "&amp;").replace(/\u00a0/g, "&nbsp;").replace(/"/g, "&quot;");

function serializeChildren(node) {
  const raw = node.localName === "script" || node.localName === "style";
  return node.childNodes.map((n) => {
    if (!(n instanceof Element)) return raw ? n.data : escapeText(n.data);
    const attrs = [...n.attributes].map(([k, v]) => ` ${k}="${escapeAttr(v)}"`).join("");
    return VOID.has(n.localName) ? `<${n.localName}${attrs}>` : `<${n.localName}${attrs}>${n.innerHTML}</${n.localName}>`;
  }).join("");
}

function parseHTML(html) {
  const root = new Element("#root");
  const stack = [root];
  const into = () => stack.at(-1).content ?? stack.at(-1);
  const pushText = (raw, decode = true) => {
    if (!raw) return;
    const text = decode ? decodeHTML(raw) : raw;
    const last = into().childNodes.at(-1);
    if (last instanceof Text) last.data += text;
    else into().append(new Text(text));
  };
  let i = 0;
  while (i < html.length) {
    const lt = html.indexOf("<", i);
    if (lt === -1) { pushText(html.slice(i)); break; }
    if (lt > i) { pushText(html.slice(i, lt)); i = lt; }
    if (html.startsWith("<!--", i)) {
      const end = html.indexOf("-->", i + 4);
      i = end === -1 ? html.length : end + 3;
      continue;
    }
    if (html.startsWith("<!", i) || html.startsWith("<?", i)) {
      const end = html.indexOf(">", i + 2);
      i = end === -1 ? html.length : end + 1;
      continue;
    }
    const endMatch = /^<\/([a-zA-Z][\w:-]*)\s*>/.exec(html.slice(i));
    if (endMatch) {
      const tag = endMatch[1].toLowerCase();
      i += endMatch[0].length;
      for (let s = stack.length - 1; s > 0; s--) {
        if (stack[s].localName === tag) { stack.length = s; break; }
        if (stack[s].localName === "template") break;
      }
      continue;
    }
    const startMatch = /^<([a-zA-Z][\w:-]*)/.exec(html.slice(i));
    if (!startMatch) { pushText("<", false); i += 1; continue; }
    const tag = startMatch[1].toLowerCase();
    let p = i + startMatch[0].length;
    const attrs = [];
    let selfClosing = false;
    let closed = false;
    while (p < html.length) {
      while (p < html.length && /\s/.test(html[p])) p++;
      if (p >= html.length) break;
      if (html[p] === ">") { p++; closed = true; break; }
      if (html[p] === "/" && html[p + 1] === ">") { selfClosing = true; p += 2; closed = true; break; }
      if (html[p] === "/") { p++; continue; }
      const nameStart = p;
      while (p < html.length && !/[\s=/>]/.test(html[p])) p++;
      const name = html.slice(nameStart, p).toLowerCase();
      if (!name) { p++; continue; }
      while (p < html.length && /\s/.test(html[p])) p++;
      let value = "";
      if (html[p] === "=") {
        p++;
        while (p < html.length && /\s/.test(html[p])) p++;
        if (html[p] === '"' || html[p] === "'") {
          const quote = html[p++];
          const closeQuote = html.indexOf(quote, p);
          if (closeQuote === -1) { value = decodeHTML(html.slice(p)); p = html.length; }
          else { value = decodeHTML(html.slice(p, closeQuote)); p = closeQuote + 1; }
        } else {
          const valStart = p;
          while (p < html.length && !/[\s>]/.test(html[p])) p++;
          value = decodeHTML(html.slice(valStart, p));
        }
      }
      attrs.push([name, value]);
    }
    if (!closed) break;
    while (AUTO_CLOSE[stack.at(-1).localName]?.has(tag)) stack.pop();
    const el = new Element(tag);
    for (const [name, value] of attrs) if (!el.hasAttribute(name)) el.setAttribute(name, value);
    into().append(el);
    if (VOID.has(tag) || selfClosing) {
      i = p;
    } else if (RAW_TEXT.has(tag)) {
      const closeRe = RAW_CLOSE[tag];
      closeRe.lastIndex = p;
      const closeMatch = closeRe.exec(html);
      const raw = closeMatch ? html.slice(p, closeMatch.index) : html.slice(p);
      if (raw) el.append(new Text(tag === "textarea" || tag === "title" ? decodeHTML(raw) : raw));
      i = closeMatch ? closeMatch.index + closeMatch[0].length : html.length;
    } else {
      stack.push(el);
      i = p;
    }
  }
  return [...root.childNodes];
}

class Node {
  childNodes = [];
  parentNode = null;
  listeners = {};

  get children() { return this.childNodes.filter((n) => n instanceof Element); }
  get firstElementChild() { return this.children[0] ?? null; }
  get nextElementSibling() {
    const all = this.parentNode?.children ?? [];
    return all[all.indexOf(this) + 1] ?? null;
  }
  get textContent() { return this.childNodes.map((n) => (n instanceof Element ? n.textContent : n.data)).join(""); }
  set textContent(value) { this.replaceChildren(String(value)); }

  adopt(kid) {
    const node = kid instanceof Node || kid instanceof Text ? kid : new Text(String(kid));
    node.remove();
    node.parentNode = this;
    return node;
  }
  append(...kids) { for (const k of spliced(kids)) this.childNodes.push(this.adopt(k)); }
  prepend(...kids) { this.childNodes.unshift(...spliced(kids).map((k) => this.adopt(k))); }
  replaceChildren(...kids) {
    for (const k of this.childNodes) k.parentNode = null;
    this.childNodes = [];
    this.append(...kids);
  }
  insertBefore(kid, before) {
    const nodes = spliced([kid]).map((k) => this.adopt(k));
    const at = before ? this.childNodes.indexOf(before) : this.childNodes.length;
    this.childNodes.splice(at, 0, ...nodes);
  }
  remove() {
    if (!this.parentNode) return;
    this.parentNode.childNodes.splice(this.parentNode.childNodes.indexOf(this), 1);
    this.parentNode = null;
  }
  cloneKids() { return this.childNodes.map((n) => (n instanceof Element ? n.cloneNode(true) : new Text(n.data))); }

  *descendants() {
    for (const kid of this.children) {
      yield kid;
      yield* kid.descendants();
    }
  }
  querySelectorAll(selector) { return [...this.descendants()].filter((e) => e.matches(selector)); }
  querySelector(selector) { return this.querySelectorAll(selector)[0] ?? null; }

  addEventListener(type, fn, options) { (this.listeners[type] ??= []).push({ fn, once: options?.once }); }
  dispatch(type, event = { target: this, preventDefault() {} }) {
    for (const l of [...(this.listeners[type] ?? [])]) {
      if (l.once) this.listeners[type].splice(this.listeners[type].indexOf(l), 1);
      l.fn.call(this, event);
    }
  }
}

class Text {
  parentNode = null;
  constructor(data) { this.data = data; }
  remove() { Node.prototype.remove.call(this); }
}

// A template's content. Inserting it moves its children into the parent and leaves it empty.
class Fragment extends Node {
  cloneNode(deep) {
    const copy = new Fragment();
    if (deep) copy.append(...this.cloneKids());
    return copy;
  }
}

const spliced = (kids) => kids.flatMap((k) => (k instanceof Fragment ? k.childNodes : [k]));

// One compound selector: tag, #id, .class, [attr], [attr=v], [attr^=v] and :not(...) of those.
const PART = /^(?:([a-z][\w-]*)|#([\w-]+)|\.([\w-]+)|\[([\w-]+)(?:(\^?=)["']?([^"'\]]*)["']?)?\]|:not\(([^()]+)\))/i;

function matchesCompound(element, compound) {
  let rest = compound;
  while (rest) {
    const m = PART.exec(rest);
    if (!m) throw new Error(`tests/dom.mjs cannot read the selector ${compound}`);
    const [all, tag, id, cls, attr, op, value, not] = m;
    if (tag && element.localName !== tag) return false;
    if (id && element.getAttribute("id") !== id) return false;
    if (cls && !element.className.split(/\s+/).includes(cls)) return false;
    if (attr) {
      const has = element.getAttribute(attr);
      if (has === null || (op === "=" && has !== value) || (op === "^=" && !has.startsWith(value))) return false;
    }
    if (not && matchesCompound(element, not)) return false;
    rest = rest.slice(all.length);
  }
  return true;
}

class Element extends Node {
  attributes = new Map();
  returnValue = "";
  _value = undefined;
  style = { setProperty(name, value) { this[name] = value; } };

  constructor(localName) {
    super();
    this.localName = localName;
    if (localName === "template") this.content = new Fragment();
    this.dataset = new Proxy({}, {
      get: (_, key) => (typeof key === "string" ? this.getAttribute(`data-${dashed(key)}`) ?? undefined : undefined),
      set: (_, key, value) => (this.setAttribute(`data-${dashed(key)}`, value), true),
      ownKeys: () => [...this.attributes.keys()].filter((k) => k.startsWith("data-")).map((k) => camel(k.slice(5))),
      getOwnPropertyDescriptor: (_, key) => {
        if (typeof key !== "string") return undefined;
        const value = this.getAttribute(`data-${dashed(key)}`);
        return value === null ? undefined : { value, enumerable: true, configurable: true, writable: true };
      },
    });
  }

  get classList() {
    return { add: (name) => this.matches(`.${name}`) || (this.className = `${this.className} ${name}`.trim()) };
  }
  getAttribute(name) { return this.attributes.get(name) ?? null; }
  setAttribute(name, value) { this.attributes.set(name, String(value)); }
  removeAttribute(name) { this.attributes.delete(name); }
  hasAttribute(name) { return this.attributes.has(name); }
  toggleAttribute(name, on = !this.hasAttribute(name)) { on ? this.setAttribute(name, "") : this.removeAttribute(name); }

  matches(selector) {
    return selector.split(",").some((alternative) => {
      const compounds = alternative.trim().split(/\s+/);
      if (!matchesCompound(this, compounds.pop())) return false;
      for (let up = this.parentNode; compounds.length && up instanceof Element; up = up.parentNode) {
        if (matchesCompound(up, compounds.at(-1))) compounds.pop();
      }
      return !compounds.length;
    });
  }
  closest(selector) {
    for (let e = this; e instanceof Element; e = e.parentNode) if (e.matches(selector)) return e;
    return null;
  }
  cloneNode(deep) {
    const copy = new Element(this.localName);
    copy.attributes = new Map(this.attributes);
    copy._value = this._value;
    if (deep) {
      copy.append(...this.cloneKids());
      copy.content?.append(this.content.cloneNode(true));
    }
    return copy;
  }

  get tHead() { return this.children.find((c) => c.localName === "thead") ?? null; }
  get tBodies() { return this.children.filter((c) => c.localName === "tbody"); }
  get rows() { return this.children.filter((c) => c.localName === "tr"); }
  get cells() { return this.children.filter((c) => c.localName === "td" || c.localName === "th"); }
  get colSpan() { return Number(this.getAttribute("colspan") ?? 1); }
  set colSpan(n) { this.setAttribute("colspan", n); }
  get innerText() { return this.textContent; }
  get innerHTML() { return serializeChildren(this.content ?? this); }
  set innerHTML(html) { (this.content ?? this).replaceChildren(...parseHTML(html === null ? "" : String(html))); }

  click() {
    let stopped = false;
    let reachedDocument = false;
    const event = {
      target: this,
      preventDefault() {},
      stopPropagation() { stopped = true; },
    };
    for (let current = this; current; current = current.parentNode) {
      if (current === document) reachedDocument = true;
      current.dispatch("click", event);
      if (stopped) return;
    }
    if (!reachedDocument) document.dispatch("click", event);
  }
  showModal() { this.open = true; }
  close(value) {
    this.open = false;
    if (value !== undefined) this.returnValue = value;
    this.dispatch("close");
  }
  focus() {}
  scrollIntoView() {}
  getBoundingClientRect() { return { top: 0, left: 0, width: 0, height: 0 }; }
}

// Properties that are their attribute.
for (const [property, attribute] of Object.entries({
  id: "id", className: "class", title: "title", type: "type", href: "href", target: "target", rel: "rel", tabIndex: "tabindex",
})) {
  Object.defineProperty(Element.prototype, property, {
    get() { return this.getAttribute(attribute) ?? ""; },
    set(value) { this.setAttribute(attribute, value); },
  });
}
for (const flag of ["hidden", "disabled"]) {
  Object.defineProperty(Element.prototype, flag, {
    get() { return this.hasAttribute(flag); },
    set(value) { this.toggleAttribute(flag, Boolean(value)); },
  });
}
Object.defineProperty(Element.prototype, "value", {
  get() {
    if (this._value !== undefined) return this._value;
    if (this.hasAttribute("value")) return this.getAttribute("value");
    // A select nobody set shows its first option, as in a browser.
    if (this.localName === "select") return this.children.find((c) => c.localName === "option")?.value ?? "";
    return this.localName === "option" ? this.textContent : "";
  },
  set(v) { this._value = String(v); },
});

function build([localName, attributes, kids]) {
  const element = new Element(localName);
  for (const [name, value] of attributes) element.setAttribute(name, value ?? "");
  const into = element.content ?? element;
  into.append(...kids.map((k) => (typeof k === "string" ? new Text(k) : build(k))));
  return element;
}

class Document extends Node {
  constructor(tree) {
    super();
    this.append(build(tree));
    this.body = this.querySelector("body");
  }
  createElement(tag) { return new Element(tag); }
  getElementById(id) { return [...this.descendants()].find((e) => e.id === id) ?? null; }
}

const document = new Document(spec.page);
const session = new Map(Object.entries(spec.session));
const requests = [];
const streams = [];

class EventSource extends Node {
  static CLOSED = 2;
  readyState = 1;
  constructor() {
    super();
    streams.push(this);
  }
  close() { this.readyState = 2; }
}

Object.assign(globalThis, {
  document,
  EventSource,
  // Never fires: a test shows a tab's content by calling what the tab's module does at load.
  MutationObserver: class { observe() {} },
  window: new Node(),
  location: new URL("http://vramstoker.test/ui/"),
  sessionStorage: {
    getItem: (k) => session.get(k) ?? null,
    setItem: (k, v) => session.set(k, String(v)),
    removeItem: (k) => session.delete(k),
  },
  // Timers never fire: a test drives the page with events and clicks, and nothing keeps node running afterwards.
  setTimeout: () => 0,
  clearTimeout: () => {},
  setInterval: () => 0,
  requestAnimationFrame: (fn) => queueMicrotask(fn),
  getComputedStyle: () => ({ backgroundColor: "" }),
  fetch: async (url, init = {}) => {
    const path = new URL(url).pathname.slice(1);
    requests.push([init.method ?? "GET", path + new URL(url).search]);
    const found = Object.hasOwn(spec.routes, path);
    return { ok: found, status: found ? 200 : 404, json: async () => (found ? spec.routes[path] : {}) };
  },
});

const settle = async () => {
  for (let i = 0; i < 5; i++) await new Promise((done) => setImmediate(done));
};
const emit = async (name, data) => {
  streams.at(-1).dispatch(name, { data: JSON.stringify(data) });
  await settle();
};
// The text of each cell, row by row, of the first table body `selector` finds.
const rows = (selector) => document.querySelector(selector).rows.map((tr) => tr.cells.map((td) => td.textContent));

await import(spec.app);
for (const module of spec.modules ?? []) await import(module);
await settle();
const run = new (Object.getPrototypeOf(async () => {}).constructor)("document", "emit", "settle", "rows", "requests", spec.script);
process.stdout.write(JSON.stringify(await run(document, emit, settle, rows, requests)));
