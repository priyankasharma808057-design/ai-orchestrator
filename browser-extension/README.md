# Sutra DevTools Bridge (Chrome and Edge)

A Manifest V3 extension that adds a **Sutra** panel to DevTools. From it you send Sutra:

- the element selected in the Elements panel (`$0`): its CSS selector, trimmed `outerHTML` and a short list of computed styles;
- console errors and warnings recorded since DevTools was opened on the tab (the last 30);
- optionally, the network requests recorded while the panel was open. Sutra drops these unless **Include network requests** is on in Settings.

Everything goes to `http://127.0.0.1:<port>/devtools` on your own PC, with the pairing key in the `X-Sutra-Bridge-Key` header. Sutra masks anything that looks like a key, token or password before the capture can reach a model.

## Install (unpacked)

1. In Sutra: **Settings → Browser DevTools bridge**, turn it on and copy the pairing key.
2. Open `chrome://extensions` (or `edge://extensions`), turn on **Developer mode**, choose **Load unpacked** and pick this `browser-extension` folder.
3. The extension's ID is `bdhefkhmdmkckabdfckhdiholhlddikd` (fixed by the `key` in `manifest.json`), which Sutra already trusts.
4. Open the extension's **Details → Extension options**, paste the key, and press **Save and test**.
5. Open DevTools on your app, pick an element, switch to the **Sutra** panel, add a note and press **Send to Sutra**. Then press Alt+Space and ask about it.

The extension asks for no access to the pages you browse. It only runs code in a page while DevTools is open on it, and only to read the selected element and the console errors.
