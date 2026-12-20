(function (root) {
  const LABELS = {
    in_transit: "In transit",
    picked_up: "In transit",
    in_city: "In your city",
    out_for_delivery: "Out for delivery",
    attempted_delivery: "Delivery attempted",
    delivered: "Delivered",
    rto: "Returned (RTO)",
    failure: "Delivery failed",
    cancelled: "Cancelled",
    undelivered: "Undelivered",
  };

  function trackingStatusLabel(f) {
    if (f.shipment_status) return LABELS[f.shipment_status] || "In transit";
    return f.tracking_number ? "Dispatched" : "-";
  }

  function relativeTime(iso, nowMs) {
    if (!iso) return "never";
    const ms = nowMs - new Date(iso).getTime();
    if (!(ms >= 0)) return "just now";
    const min = Math.floor(ms / 60000);
    if (min < 1) return "just now";
    if (min < 60) return min + " min ago";
    const hours = Math.floor(min / 60);
    if (hours < 24) return hours + " h ago";
    return Math.floor(hours / 24) + " d ago";
  }

  const api = { trackingStatusLabel, relativeTime };
  if (typeof module !== "undefined" && module.exports) module.exports = api;
  else root.TrackingLabel = api;
})(typeof window !== "undefined" ? window : globalThis);
