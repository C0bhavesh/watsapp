// Draws the header bar (customer, order, amount, progress dots, AI buttons).
// All wording and rules come from ChatState; this file only maps the model onto the DOM.
(function (root) {
  const byId = (id) => document.getElementById(id);

  function setText(id, text) {
    const node = byId(id);
    node.textContent = text;
    node.hidden = !text;
  }

  function renderDots(model) {
    const box = byId("bar-dots");
    box.textContent = "";
    box.hidden = model.dots.length === 0;
    if (box.hidden) return;
    box.setAttribute("aria-label", "Order progress: " + model.stageLabel);
    model.dots.forEach((d, i) => {
      if (i > 0) {
        const bar = document.createElement("u");
        if (d.state !== "todo") bar.className = "d";
        box.appendChild(bar);
      }
      const dot = document.createElement("i");
      dot.className = d.state === "done" ? "d" : d.state === "now" ? "n" : "";
      box.appendChild(dot);
    });
  }

  function render(thread, order) {
    const model = ChatState.barModel(thread || {}, order || null);
    byId("chat-header-phone").textContent = model.name;
    byId("chat-header-number").textContent = model.name === model.phone ? "" : model.phone;
    byId("bar-order").hidden = !model.hasOrder;
    byId("bar-sep").hidden = !model.hasOrder;
    byId("bar-order-name").textContent = model.orderName;
    byId("bar-pay").textContent = model.payLine;
    setText("bar-amount", model.amount);
    renderDots(model);
    setText("bar-stage", model.stageLabel);
    byId("order-next-step").textContent = model.nextStep;
    setAi(ChatState.aiControlsOf(thread || {}));
  }

  // The AI buttons belong to the chat, not the order. Both always show; the one that would do
  // nothing is dimmed (aria-disabled, kept focusable), and a muted chat shows No AI as pressed.
  function setAi(state) {
    byId("bar-ai").hidden = false;
    const mute = byId("no-more-ai-btn");
    mute.setAttribute("aria-pressed", state.muted ? "true" : "false");
    mute.setAttribute("aria-disabled", state.canMute ? "false" : "true");
    byId("resume-ai-btn").setAttribute("aria-disabled", state.canResume ? "false" : "true");
  }

  root.ChatBar = { render, setAi };
})(typeof window !== "undefined" ? window : globalThis);
