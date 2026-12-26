(function(){
  "use strict";
  const T = globalThis.__TAURI__;
  if (!T || !globalThis.StarDiveSurface) return;
  const invoke = T.core.invoke;
  const listen = T.event.listen;
  const stack = document.getElementById("pinnedStack");
  if (!stack) return;

  const view = globalThis.StarDiveSurface.createView(document);
  const store = globalThis.StarDiveSurface.createStore({
    onTick: view.tick,
    onAction(payload){
      Promise.resolve(invoke("ui_action", {
        surfaceId: payload.surface_id,
        action: payload.action,
        epoch: payload.epoch ?? null,
        context: payload.context ?? null,
      })).catch(() => {});
    },
    onInsert(text){
      Promise.resolve(invoke("answer_insert", { text })).catch(() => {});
    },
    onChange(){
      render();
    },
  });

  function render(){
    view.reset();
    stack.replaceChildren();
    if (!store.pinned.length){
      Promise.resolve(invoke("pinned_layout", { visible: false, height: 84 })).catch(() => {});
      return;
    }
    for (const entry of store.pinned){
      stack.appendChild(globalThis.StarDiveSurface.renderEntryDom(document, entry, store, { compact: true, view }));
    }
    view.layout(() => {
      const h = Math.max(72, Math.min(420, Math.ceil(stack.getBoundingClientRect().height) + 16));
      Promise.resolve(invoke("pinned_layout", { visible: true, height: h })).catch(() => {});
    });
  }

  view.connect(store, listen);
})();
