// @ts-check
/**
 * install_app.js - The page as an app of its own: a window without tabs and address bar, with its own icon.
 *
 * Chrome and Edge say when the page can be installed, once and early, so the listener is set as soon as
 * this file loads. Safari has no such event: there the player adds the page to the home screen by hand.
 */
const ICON = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 3v11M7.5 10l4.5 4.5L16.5 10M4 16v3a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-3"/></svg>';

/** @type {any} */
let offer = null;
/** @type {Set<() => void>} */
const watchers = new Set();
/** @param {any} event */
function setOffer(event) {
  offer = event;
  for (const watcher of watchers) watcher();
}

/** @param {any} win */
export function watchInstall(win) {
  win?.addEventListener?.('beforeinstallprompt', setOffer);
  win?.addEventListener?.('appinstalled', () => setOffer(null));
}

/**
 * Opened from an iPhone's home screen, nothing keeps the page clear of the bar at the bottom edge.
 * Without viewport-fit=cover, Safari leaves that strip free itself.
 * @param {any} win
 */
export function fitHomeScreenApp(win) {
  if (!win?.navigator?.standalone) return;
  const meta = win.document.querySelector('meta[name="viewport"]');
  meta?.setAttribute('content', meta.getAttribute('content').replace(/,\s*viewport-fit=cover/, ''));
}

watchInstall(globalThis.window);
fitHomeScreenApp(globalThis.window);

/**
 * The button on the home page. It is only there while the browser offers to install the page.
 * @param {Document} doc
 * @returns {{ button: HTMLButtonElement, destroy: () => void }}
 */
export function createInstallButton(doc) {
  const button = doc.createElement('button');
  button.type = 'button';
  button.innerHTML = ICON;
  button.title = '装成应用：在自己的窗口里打开，不带标签页和地址栏';
  button.setAttribute('aria-label', '装成应用');
  const sync = () => { button.hidden = !offer; };
  sync();
  watchers.add(sync);
  button.addEventListener('click', async () => {
    const asked = offer;
    if (!asked) return;
    // An offer can be used once. The browser makes a new one if the player says no and comes back.
    setOffer(null);
    try { await asked.prompt(); } catch { /* the browser no longer offers it */ }
  });
  return { button, destroy: () => { watchers.delete(sync); } };
}
