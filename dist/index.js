import { createElement as h } from "react";
import {
  registerNodeKind, baseNode, pin, runWorkerJob, loadSignal,
  ParamRow, CustomSelect, NumericParamInput, inputStyle, useParamHelpers,
} from "@merlin/plugin-api";

// Sign-in happens in the browser the worker opens. Canvas shows a worker stage on the card, where a long link is
// cut short, so the sign-in stages also get a notice at the top of the window whose text can be selected and copied.
const SIGN_IN = /^(Approve TapNow for Unreal Canvas in your browser|Waiting for you to approve TapNow for Unreal Canvas|Open this link to sign in to TapNow: (https:\/\/\S+))$/;
let banner;
let bannerRun;
let bannerTimer;

function hideBanner() {
  clearTimeout(bannerTimer);
  banner?.remove();
  banner = undefined;
  bannerRun = undefined;
}

function onServiceProgress(event) {
  const detail = event?.detail;
  const run = detail?.execution_id;
  if (!run || typeof detail.status !== "string") return;
  const match = SIGN_IN.exec(detail.status);
  if (!match) {
    if (bannerRun === run) hideBanner();
    return;
  }
  if (!banner) {
    banner = document.createElement("aside");
    banner.setAttribute("role", "status");
    banner.style.cssText = "position:fixed;top:16px;left:50%;transform:translateX(-50%);z-index:2147483647;" +
      "max-width:min(720px,90vw);overflow-wrap:anywhere;background:#141414;color:#f4f4f5;padding:12px 18px;" +
      "border:1px solid #3ee0b0;border-radius:8px;font:14px/1.4 sans-serif;user-select:text";
    document.body.append(banner);
  }
  bannerRun = run;
  const text = match[2]
    ? `TapNow sign-in: open this link in your browser and approve TapNow for Unreal Canvas. ${match[2]}`
    : "TapNow sign-in: approve TapNow for Unreal Canvas on the TapNow page that opened in your browser.";
  if (banner.textContent !== text) banner.textContent = text;
  clearTimeout(bannerTimer);
  bannerTimer = setTimeout(hideBanner, 10 * 60 * 1000);
}

window.addEventListener("services-progress", onServiceProgress, { signal: loadSignal });
loadSignal.addEventListener("abort", hideBanner, { once: true });

const COLOR = "#3ee0b0";
const MODELS = [
  { value: "seedream-5-pro", label: "Seedream 5.0 Pro (1K or 2K, up to 10 references)" },
  { value: "seedream-5-lite", label: "Seedream 5.0 Lite (2K or 3K, up to 14 references)" },
];
const RESOLUTIONS = {
  "seedream-5-pro": [
    { value: "1K", label: "1K" },
    { value: "2K", label: "2K" },
  ],
  "seedream-5-lite": [
    { value: "2K", label: "2K" },
    { value: "3K", label: "3K" },
  ],
};
const ASPECTS = ["16:9", "1:1", "4:3", "3:4", "9:16", "3:2", "2:3", "21:9"].map((value) => ({ value, label: value }));
const DEFAULTS = { prompt: "", model: "seedream-5-pro", resolution: "2K", aspectRatio: "16:9", count: 1 };

function shownParams(params) {
  const out = { ...DEFAULTS, ...params };
  const allowed = (RESOLUTIONS[out.model] || RESOLUTIONS["seedream-5-pro"]).map((item) => item.value);
  if (!allowed.includes(out.resolution)) out.resolution = "2K";
  return out;
}

function workerInput(value, made) {
  if (Array.isArray(value)) value = value[0];
  if (value instanceof Blob) {
    const url = URL.createObjectURL(value);
    made.push(url);
    return url;
  }
  return typeof value === "string" ? value : "";
}

const note = (text) => h("p", {
  style: { margin: 0, fontSize: 12, lineHeight: 1.5, color: "var(--color-text-secondary)" },
}, text);

function SeedreamEditor({ node, canvasId }) {
  const { setParam, readOnly } = useParamHelpers(canvasId, node.id, node.pins);
  const p = shownParams(node.params);
  const row = (label, key, control) => h(ParamRow, { label, paramKey: key }, control);
  return h("fieldset", { disabled: readOnly, style: { border: 0, padding: 0, margin: 0, display: "grid", gap: 6 } },
    row("Prompt", "prompt", h("textarea", {
      value: p.prompt, rows: 4, maxLength: 4000, placeholder: "What Seedream should make from the snapshot",
      style: { ...inputStyle, width: "100%", resize: "vertical" },
      onChange: (event) => setParam("prompt", event.target.value),
    })),
    row("Model", "model", h(CustomSelect, {
      value: p.model, options: MODELS, onChange: (value) => {
        const next = shownParams({ ...p, model: value });
        setParam("model", value);
        if (next.resolution !== p.resolution) setParam("resolution", next.resolution);
      },
    })),
    row("Resolution", "resolution", h(CustomSelect, {
      value: p.resolution, options: RESOLUTIONS[p.model], onChange: (value) => setParam("resolution", value),
    })),
    row("Aspect ratio", "aspectRatio", h(CustomSelect, {
      value: p.aspectRatio, options: ASPECTS, onChange: (value) => setParam("aspectRatio", value),
    })),
    row("Images", "count", h(NumericParamInput, {
      value: p.count, min: 1, max: 4, step: 1, integer: true, ariaLabel: "Images",
      onCommit: (value) => setParam("count", value),
    })),
    note("Wire a Toolbox > Viewport Snapshot into Image. Viewport Render starts Play In Editor; this node does not. " +
      "Extra reference pins are optional. Generation spends Tapies on your TapNow account."));
}

registerNodeKind({
  kind: "tapnowCanvas.seedream",
  editor: SeedreamEditor,
  meta: {
    label: "TapNow Seedream", color: COLOR, category: "Generate",
    description: "Image to image with ByteDance Seedream 5.0 through your TapNow account. " +
      "Connect a Viewport Snapshot, write a prompt, and choose Seedream 5.0 Pro or Lite.",
  },
  factory: (position = { x: 0, y: 0 }) => baseNode("tapnowCanvas.seedream", "TapNow Seedream", position, [
    pin("image", "image", "input", { label: "Viewport snapshot" }),
    pin("reference_2", "image", "input", { label: "Extra reference" }),
    pin("reference_3", "image", "input", { label: "Extra reference" }),
    pin("reference_4", "image", "input", { label: "Extra reference" }),
    pin("result", "image", "output", { label: "Image" }),
  ], { ...DEFAULTS }),
  traits: { isGeneration: true, canvasPlacement: true },
  adapter: {
    handles: ["tapnowCanvas.seedream"],
    async run({ node, inputs, signal, onProgress, canvasId, requireReviewedModels, live }) {
      if (live) throw new Error("Run TapNow Seedream once, outside the live loop.");
      const made = [];
      try {
        const image = workerInput(inputs?.image, made);
        if (!image) {
          throw new Error("Wire a Viewport Snapshot into TapNow Seedream. Use Toolbox > Viewport Snapshot, not Viewport Render.");
        }
        const params = shownParams(node.params);
        const wired = typeof inputs?.prompt === "string" ? inputs.prompt.trim() : "";
        if (wired) params.prompt = wired;
        if (!String(params.prompt || "").trim()) throw new Error("Write a prompt for TapNow Seedream.");
        const result = await runWorkerJob("tapnow-canvas-image", {
          inputs: {
            image,
            reference_2: workerInput(inputs?.reference_2, made),
            reference_3: workerInput(inputs?.reference_3, made),
            reference_4: workerInput(inputs?.reference_4, made),
          },
          params,
        }, { signal, onProgress, canvasId, nodeId: node.id, requireReviewedModels });
        const paths = result.image_paths || (result.image ? [result.image] : []);
        if (!paths.length) throw new Error("TapNow returned no image.");
        const files = {};
        paths.forEach((path, index) => {
          files[index === 0 ? "result" : `image_${index + 1}`] = path;
        });
        return { outputFilePaths: files };
      } finally {
        made.forEach((url) => URL.revokeObjectURL(url));
      }
    },
  },
});

const CARDS = {
  login: {
    label: "TapNow Sign In",
    description: "Sign in to your TapNow account in the browser, so Seedream can generate with your Tapies.",
  },
  status: {
    label: "TapNow Account Status",
    description: "Shows whether this computer is signed in to TapNow and how many Tapies the account can spend.",
  },
};

for (const [op, card] of Object.entries(CARDS)) {
  const kind = `tapnowCanvas.${op}`;
  registerNodeKind({
    kind,
    editor: () => note(card.description),
    meta: { label: card.label, color: COLOR, category: "Custom", description: card.description },
    factory: (position = { x: 0, y: 0 }) => baseNode(kind, card.label, position, [pin("text", "text", "output")], {}),
    traits: { isGeneration: true, canvasPlacement: true },
    adapter: {
      handles: [kind],
      async run({ node, signal, onProgress, canvasId, requireReviewedModels, live }) {
        if (live) throw new Error(`Run ${card.label} once, outside the live loop.`);
        const result = await runWorkerJob(`tapnow-canvas-${op}`, { inputs: {}, params: {} },
          { signal, onProgress, canvasId, nodeId: node.id, requireReviewedModels });
        return { outputValues: { text: result.text } };
      },
    },
  });
}
