// WhatsApp-style formatting for the chat panel. Dependency-free plain script (also CommonJS for
// tests). Builds DOM nodes only: message content must never be injected as markup.
"use strict";

(function (root) {
  const ZWSP = "​";
  const MARKERS = { "*": "strong", "_": "em", "~": "s", "`": "code" };
  const IMAGE_SUFFIXES = [".shopify.com", ".shopifycdn.com"];
  const IMAGE_APEXES = ["shopify.com", "shopifycdn.com"];

  function isWordChar(ch) {
    return /[\p{L}\p{N}]/u.test(ch);
  }

  function canOpen(text, i) {
    const prev = i > 0 ? text[i - 1] : "";
    const next = text[i + 1];
    if (next === undefined || /\s/.test(next) || next === ZWSP || next === text[i]) return false;
    return prev === "" || (!isWordChar(prev) && prev !== ZWSP);
  }

  function canClose(text, j) {
    const prev = text[j - 1];
    const next = text[j + 1];
    if (prev === undefined || /\s/.test(prev) || prev === ZWSP || prev === text[j]) return false;
    return next === undefined || !isWordChar(next);
  }

  function findClose(text, i) {
    const marker = text[i];
    for (let j = i + 1; j < text.length; j++) {
      if (text[j] === "\n") return -1;
      if (text[j] === marker && canClose(text, j)) return j;
    }
    return -1;
  }

  function tokenize(text) {
    const out = [];
    let buf = "";
    let i = 0;
    const flush = () => {
      if (buf) out.push({ t: "text", v: buf });
      buf = "";
    };
    while (i < text.length) {
      const ch = text[i];
      const tag = MARKERS[ch];
      if (tag && canOpen(text, i)) {
        const j = findClose(text, i);
        if (j !== -1) {
          flush();
          const inner = text.slice(i + 1, j);
          out.push(
            tag === "code"
              ? { t: "code", c: [{ t: "text", v: inner }] }
              : { t: tag, c: tokenize(inner) }
          );
          i = j + 1;
          continue;
        }
      }
      buf += ch;
      i++;
    }
    flush();
    return out;
  }

  function appendNodes(parent, nodes, doc) {
    for (const node of nodes) {
      if (node.t === "text") {
        parent.appendChild(doc.createTextNode(node.v));
      } else {
        const elem = doc.createElement(node.t);
        appendNodes(elem, node.c, doc);
        parent.appendChild(elem);
      }
    }
  }

  function renderWhatsAppText(container, text, doc) {
    appendNodes(container, tokenize(String(text === null || text === undefined ? "" : text)),
      doc || document);
  }

  function isAllowedImageUrl(url) {
    if (typeof url !== "string" || !url || url.length > 2048) return false;
    let parsed;
    try {
      parsed = new URL(url);
    } catch (e) {
      return false;
    }
    if (parsed.protocol !== "https:") return false;
    const host = parsed.hostname;
    return IMAGE_APEXES.includes(host) || IMAGE_SUFFIXES.some((s) => host.endsWith(s));
  }

  const api = { tokenize, renderWhatsAppText, isAllowedImageUrl };
  if (typeof module !== "undefined" && module.exports) module.exports = api;
  root.WaFormat = api;
})(typeof window !== "undefined" ? window : globalThis);
