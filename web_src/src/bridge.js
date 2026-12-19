import { toRaw } from 'vue';

function toCloneable(value) {
  return value === undefined ? undefined : JSON.parse(JSON.stringify(value));
}

export function getBridge() {
  return window.AstrBotPluginView || null;
}

export async function waitBridgeReady() {
  const bridge = getBridge();
  if (!bridge) return null;
  try {
    return await bridge.ready();
  } catch {
    return bridge.getContext?.() || null;
  }
}

export function onBridgeContext(handler) {
  const bridge = getBridge();
  if (!bridge || typeof bridge.onContext !== 'function') return () => {};
  return bridge.onContext(handler);
}

export async function apiGet(endpoint, params) {
  const bridge = getBridge();
  if (!bridge) throw new Error('请在 AstrBot 管理面板中打开此插件页面。');
  return bridge.apiGet(endpoint, toCloneable(params));
}

export async function apiPost(endpoint, body) {
  const bridge = getBridge();
  if (!bridge) throw new Error('请在 AstrBot 管理面板中打开此插件页面。');
  return bridge.apiPost(endpoint, toCloneable(body));
}

export function raw(value) {
  const unwrapped = toRaw(value);
  return Array.isArray(unwrapped) ? toRaw(unwrapped[0]) : unwrapped;
}
