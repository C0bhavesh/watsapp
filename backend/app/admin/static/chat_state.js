// Pure logic for the admin chats page: queue lanes, order stage, header-bar wording and the one
// primary action. No DOM here so it can be unit-tested under node (see test_chat_state_js.py).
(function (root) {
  const STAGES = ["Placed", "Confirmed", "Address", "Dispatched", "Delivered"];
  const LANES = [
    { id: "needs", label: "Needs you" },
    { id: "bot", label: "Bot handling" },
    { id: "done", label: "Done" },
  ];
  const ADDRESS_CONFIRMED_TAG = "address-confirmed";

  function laneOf(t) {
    if (t.ai_paused || t.case_open || t.exchange_unprocessed || t.ai_muted) return "needs";
    if (t.order_state === "delivered" || t.order_state === "cancelled") return "done";
    return "bot";
  }

  const ORDER_STATE_REASON = {
    open: "Not dispatched",
    dispatched: "Dispatched",
    delivered: "Delivered",
    cancelled: "Cancelled",
  };

  function reasonOf(t) {
    if (t.case_open) return "Complaint open";
    if (t.exchange_unprocessed) return "Exchange requested";
    if (t.ai_paused) return "Waiting for you";
    if (t.ai_muted) return "No AI";
    return ORDER_STATE_REASON[t.order_state] || "";
  }

  function groupByLane(threads) {
    const groups = LANES.map((l) => ({ id: l.id, label: l.label, threads: [] }));
    for (const t of threads) groups.find((g) => g.id === laneOf(t)).threads.push(t);
    return groups.filter((g) => g.threads.length > 0);
  }

  function isDispatched(order) {
    const status = String(order.fulfillment_status || "").toLowerCase();
    return (order.fulfillments || []).length > 0 || status === "fulfilled" || status === "partial";
  }

  function isDelivered(order) {
    return (order.fulfillments || []).some((f) => f.shipment_status === "delivered");
  }

  function stageOf(order) {
    if (!order) return null;
    if (order.cancelled_at) return { cancelled: true, index: -1, label: "Cancelled" };
    let index = 0;
    if (order.confirmation_status === "confirmed") index = 1;
    if ((order.tags || []).includes(ADDRESS_CONFIRMED_TAG)) index = Math.max(index, 2);
    if (isDispatched(order)) index = 3;
    if (isDelivered(order)) index = 4;
    return { cancelled: false, index, label: STAGES[index] };
  }

  function primaryActionOf(order, thread) {
    const stage = stageOf(order);
    if (!stage || stage.cancelled || stage.index === 4) return null;
    if (thread && thread.exchange_unprocessed) return { id: "exchange", label: "Process exchange" };
    if (stage.index === 3) {
      return order.tracking_url
        ? { id: "track", label: "Track parcel", url: order.tracking_url }
        : null;
    }
    return { id: "dispatch", label: "Dispatch" };
  }

  function nextStepOf(order, thread) {
    const stage = stageOf(order);
    if (!stage) return "";
    if (stage.cancelled) return "This order was cancelled. Nothing is due.";
    if (stage.index === 4) return "Delivered. Nothing left to do.";
    if (thread && thread.exchange_unprocessed) {
      return "The customer asked for an exchange. Process it from the Fulfilment tab.";
    }
    if (stage.index === 3) return "With the courier. Track it from the Fulfilment tab.";
    if (stage.index === 0) return "Waiting for the customer to confirm the order.";
    return "Not dispatched yet.";
  }

  function formatMoney(amount, currency) {
    if (amount === null || amount === undefined || amount === "") return "";
    const n = Number(amount);
    if (!Number.isFinite(n)) return "";
    const text = n.toLocaleString("en-IN", { maximumFractionDigits: 2 });
    return !currency || currency === "INR" ? "\u20B9" + text : text + " " + currency;
  }

  function isPaid(order) {
    return String(order.financial_status || "").toLowerCase() === "paid";
  }

  function payLineOf(order) {
    if (order.cancelled_at) return "Nothing due";
    if (order.is_cod) {
      if (order.amount_due_on_delivery) {
        return "COD " + formatMoney(order.amount_due_on_delivery, order.total_currency) + " due";
      }
      if (isPaid(order)) return "COD, collected";
      return "COD " + formatMoney(order.total_amount, order.total_currency) + " due";
    }
    return isPaid(order) ? "Paid online" : "Payment pending";
  }

  function barModel(thread, order) {
    const base = {
      name: thread.customer_name || thread.phone || "",
      phone: thread.phone || "",
      hasOrder: Boolean(order),
    };
    const stage = stageOf(order);
    if (!stage) {
      return { ...base, orderName: "", payLine: "", amount: "", stageLabel: "", cancelled: false,
        dots: [], primary: null, nextStep: "" };
    }
    const dots = stage.cancelled
      ? []
      : STAGES.map((label, i) => ({
          label,
          state: i < stage.index ? "done" : i === stage.index ? "now" : "todo",
        }));
    return {
      ...base,
      orderName: order.order_name,
      payLine: payLineOf(order),
      amount: formatMoney(order.total_amount, order.total_currency),
      stageLabel: stage.label,
      cancelled: stage.cancelled,
      dots,
      primary: primaryActionOf(order, thread),
      nextStep: nextStepOf(order, thread),
    };
  }

  const api = {
    STAGES, LANES, laneOf, reasonOf, groupByLane, stageOf, primaryActionOf,
    nextStepOf, payLineOf, formatMoney, barModel,
  };
  if (typeof module !== "undefined" && module.exports) module.exports = api;
  else root.ChatState = api;
})(typeof window !== "undefined" ? window : globalThis);
