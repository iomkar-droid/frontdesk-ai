/* FrontDesk chat widget. Company websites add:
   <script src="https://YOUR-SERVER/embed.js" data-key="pk_..." async></script>
   The chat opens in a frame from our server. The website must be listed under "Allowed websites" in Settings. */
(function () {
  var me = document.currentScript, key = me && me.getAttribute("data-key");
  if (!key) return;
  var base = new URL(me.src).origin, open = false;
  var btn = document.createElement("button"), frame = document.createElement("iframe");
  btn.textContent = "Chat with us";
  btn.setAttribute("aria-label", "Open chat");
  btn.style.cssText = "position:fixed;right:16px;bottom:16px;z-index:2147483647;padding:12px 18px;border:0;border-radius:24px;background:#0b6e6e;color:#fff;font:15px system-ui,sans-serif;cursor:pointer;box-shadow:0 2px 10px rgba(0,0,0,.25)";
  frame.title = "Chat";
  frame.style.cssText = "display:none;position:fixed;right:16px;bottom:70px;z-index:2147483647;width:min(380px,calc(100vw - 32px));height:min(560px,calc(100vh - 100px));border:1px solid #d9e0e7;border-radius:12px;background:#fff;box-shadow:0 4px 24px rgba(0,0,0,.3)";
  btn.onclick = function () {
    open = !open;
    if (open && !frame.src) frame.src = base + "/chat/" + encodeURIComponent(key);   // load only when first opened
    frame.style.display = open ? "block" : "none";
    btn.textContent = open ? "Close chat" : "Chat with us";
  };
  document.body.appendChild(frame);
  document.body.appendChild(btn);
})();
