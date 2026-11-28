// [data-graph-src] の要素に Cytoscape.js で関係図を描く。
// データは /api/graph/* が返す elements。各要素の data.label / kind / href / detail を使う。
// 文字列はすべて textContent で入れ、HTML として解釈させない。
(() => {
  "use strict";

  const MIN_NODE = 18;
  const NODE_PER_LOG = 10;
  const MAX_NODE = 64;
  const DARK_QUERY = window.matchMedia("(prefers-color-scheme: dark)");

  const cssVar = (name) => getComputedStyle(document.documentElement).getPropertyValue(name).trim();

  // 件数・次数は桁が大きく違うので対数で大きさにする
  const sizeOf = (n) => Math.min(MAX_NODE, MIN_NODE + NODE_PER_LOG * Math.log10((n || 0) + 1));

  function graphStyle() {
    const c = {
      text: cssVar("--text"), muted: cssVar("--muted"), surface: cssVar("--surface"),
      surface2: cssVar("--surface-2"), border: cssVar("--border"), accent: cssVar("--accent"),
      accentSoft: cssVar("--accent-soft"), user: cssVar("--user"), userSoft: cssVar("--user-soft"),
      tool: cssVar("--tool"), warn: cssVar("--warn"), warnSoft: cssVar("--warn-soft"),
    };
    return [
      { selector: "node", style: {
        "label": "data(label)", "color": c.text, "font-size": 11, "text-wrap": "ellipsis",
        "text-max-width": 140, "text-valign": "bottom", "text-margin-y": 4,
        "background-color": c.accent, "width": (n) => sizeOf(n.data("count") ?? n.data("degree")),
        "height": (n) => sizeOf(n.data("count") ?? n.data("degree")),
        "text-outline-color": c.surface, "text-outline-width": 2,
      } },
      { selector: "node[kind = 'wing']", style: {
        "background-color": c.surface2, "background-opacity": 0.6, "border-color": c.border, "border-width": 1,
        "shape": "round-rectangle", "text-valign": "top", "text-halign": "center", "font-weight": "bold",
        "font-size": 13, "padding": 14, "text-margin-y": -4, "text-max-width": 400,
      } },
      { selector: "node[kind = 'room']", style: { "background-color": c.accent } },
      { selector: "node[kind = 'entity']", style: { "background-color": c.accent } },
      { selector: "node[kind = 'entity-center']", style: {
        "background-color": c.warn, "font-weight": "bold", "font-size": 13,
      } },
      { selector: "node[depth = 2]", style: { "background-opacity": 0.55 } },
      // 全体の画面（対象の関係図）：プロジェクトと機材を色で分ける
      { selector: "node[tkind = 'project']", style: { "background-color": c.warn } },
      { selector: "node[tkind = 'machine']", style: { "background-color": c.user, "shape": "round-rectangle" } },
      { selector: "node[tkind = 'concept'], node[tkind = 'event']", style: { "background-color": c.muted } },
      { selector: "node[kind = 'session']", style: {
        "background-color": c.user, "shape": "round-rectangle", "width": 36, "height": 24,
        "text-max-width": 220, "font-weight": "bold",
      } },
      { selector: "node[kind = 'segment']", style: {
        "background-color": c.userSoft, "border-color": c.user, "border-width": 1.5,
        "shape": "round-rectangle", "width": 28, "height": 18,
      } },
      { selector: "node[kind = 'chunk'], node[kind = 'chunk-current']", style: {
        "background-color": c.surface2, "border-color": c.muted, "border-width": 1,
        "shape": "rectangle", "width": 20, "height": 20, "text-valign": "center", "text-margin-y": 0,
        "font-size": 10, "text-outline-width": 0,
      } },
      { selector: "node[kind = 'chunk-current']", style: { "border-color": c.warn, "border-width": 3 } },
      { selector: "node[kind = 'fact'], node[kind = 'fact-invalid']", style: {
        "background-color": c.tool, "shape": "diamond", "width": 16, "height": 16, "font-size": 10,
        "color": c.tool,
      } },
      { selector: "node[kind = 'fact-invalid']", style: { "background-opacity": 0.35 } },
      { selector: "node[center = 1]", style: { "border-color": c.text, "border-width": 3 } },
      { selector: "edge", style: {
        "curve-style": "bezier", "width": 1.2, "line-color": c.border, "target-arrow-color": c.border,
        "target-arrow-shape": "triangle", "arrow-scale": 0.8, "label": "data(label)", "font-size": 9,
        "color": c.muted, "text-rotation": "autorotate", "text-outline-color": c.surface,
        "text-outline-width": 2,
      } },
      { selector: "edge[kind = 'tunnel']", style: {
        "line-color": c.warn, "target-arrow-color": c.warn, "width": (e) => 1.5 + Math.log2(e.data("count") || 1),
        "loop-direction": "-45deg", "loop-sweep": "-60deg",
      } },
      { selector: "edge[kind = 'together']", style: {
        "target-arrow-shape": "none", "line-color": c.muted, "opacity": 0.75,
        "width": (e) => e.data("w") ?? 1 + Math.log2(e.data("count") || 1),
      } },
      { selector: "edge[kind = 'triple']", style: { "line-color": c.muted, "target-arrow-color": c.muted } },
      { selector: "edge[kind = 'triple-invalid']", style: { "line-style": "dotted", "opacity": 0.6 } },
      { selector: "edge[kind = 'hallway']", style: {
        "line-color": c.user, "line-style": "dashed", "target-arrow-shape": "none", "width": 2,
      } },
      { selector: "edge[kind = 'contains'], edge[kind = 'placed']", style: {
        "target-arrow-shape": "none", "line-color": c.border,
      } },
      { selector: "edge[kind = 'role'], edge[kind = 'role-subject'], edge[kind = 'derived']", style: {
        "line-color": c.tool, "target-arrow-color": c.tool, "opacity": 0.7,
      } },
      { selector: "edge[kind = 'role-subject']", style: { "target-arrow-shape": "none", "line-style": "dashed" } },
      { selector: ":selected", style: {
        "border-color": c.text, "border-width": 3, "line-color": c.text, "target-arrow-color": c.text,
      } },
      { selector: ".faded", style: { "opacity": 0.15 } },
    ];
  }

  // 一緒に出た回数の線は、その図でいちばん多い組を最大の太さにする（対数で。回数の桁が大きく違うため）
  const EDGE_MIN_W = 1;
  const EDGE_MAX_W = 10;

  function scaleTogether(cy) {
    const edges = cy.edges("[kind = 'together']");
    const max = Math.max(1, ...edges.map((e) => e.data("count") || 1));
    edges.forEach((e) => {
      const ratio = max > 1 ? Math.log(e.data("count") || 1) / Math.log(max) : 1;
      e.data("w", EDGE_MIN_W + (EDGE_MAX_W - EDGE_MIN_W) * ratio);
    });
  }

  // palace マップ用：wing を左上から行単位で並べ、各 wing の room を格子状に置く。
  // 力学レイアウトは入れ子の枠どうしが重なりやすいので、位置をこちらで決める。
  const ROOM_CELL = 120;
  const WING_GAP = 70;
  const ROW_WIDTH = 1150;
  const CONCENTRIC_MAX_NODES = 40;
  const CONCENTRIC_SPACING = 56; // 名前が隣と重ならない間隔

  function palacePositions(cy) {
    const pos = {};
    let x = 0;
    let y = 0;
    let rowHeight = 0;
    const wings = cy.nodes("[kind = 'wing']").sort((a, b) => (b.data("count") || 0) - (a.data("count") || 0));
    wings.forEach((wing) => {
      const rooms = wing.children().sort((a, b) => (b.data("count") || 0) - (a.data("count") || 0));
      const cols = Math.max(1, Math.ceil(Math.sqrt(rooms.length)));
      const rows = Math.max(1, Math.ceil(rooms.length / cols));
      const w = cols * ROOM_CELL;
      const h = rows * ROOM_CELL;
      if (x > 0 && x + w > ROW_WIDTH) {
        x = 0;
        y += rowHeight + WING_GAP;
        rowHeight = 0;
      }
      rooms.forEach((room, i) => {
        pos[room.id()] = { x: x + (i % cols) * ROOM_CELL + ROOM_CELL / 2, y: y + Math.floor(i / cols) * ROOM_CELL + ROOM_CELL / 2 };
      });
      x += w + WING_GAP;
      rowHeight = Math.max(rowHeight, h);
    });
    return pos;
  }

  function layoutOptions(name, cy) {
    if (name === "palace") {
      const pos = palacePositions(cy);
      return { name: "preset", positions: (n) => pos[n.id()], fit: true, padding: 24, animate: false };
    }
    // 同心円は数十ノードまで。それを超えると 1 周に詰まって読めないので力学レイアウトにする
    if (name === "concentric" && cy.nodes().length <= CONCENTRIC_MAX_NODES) {
      return { name, concentric: (n) => 10 - (n.data("depth") ?? 0), levelWidth: () => 1,
               minNodeSpacing: CONCENTRIC_SPACING, spacingFactor: 1.4, animate: false };
    }
    if (name === "breadthfirst") {
      const root = cy.nodes("[kind = 'session'], [kind = 'room']").first();
      return { name, directed: true, spacingFactor: 1.1, animate: false,
               roots: root.nonempty() ? root : undefined };
    }
    return { name: "cose", animate: false, nodeRepulsion: () => 9000, idealEdgeLength: () => 90,
             nestingFactor: 0.9, gravity: 0.6, numIter: 1500, padding: 20 };
  }

  function showPanel(panel, data) {
    panel.replaceChildren();
    const title = document.createElement("div");
    title.className = "graph-panel-title";
    title.textContent = data.detail_label || data.label || data.id;
    panel.append(title);
    if (Array.isArray(data.detail) && data.detail.length) {
      const table = document.createElement("table");
      table.className = "kv";
      for (const [k, v] of data.detail) {
        const tr = table.insertRow();
        const th = document.createElement("th");
        th.textContent = String(k);
        tr.append(th);
        tr.insertCell().textContent = String(v);
      }
      panel.append(table);
    }
    // href は API が組み立てた同一オリジンの相対パスだけを受け付ける
    if (typeof data.href === "string" && data.href.startsWith("/") && !data.href.startsWith("//")) {
      const a = document.createElement("a");
      a.href = data.href;
      a.textContent = "開く →";
      panel.append(a);
    }
  }

  async function mount(root) {
    const status = root.querySelector(".graph-status");
    const panel = root.querySelector(".graph-panel");
    if (typeof window.cytoscape !== "function") {
      status.textContent = "Cytoscape.js を読み込めませんでした（下の表で同じ内容を確認できます）";
      return;
    }
    let payload;
    try {
      const res = await fetch(root.dataset.graphSrc, { headers: { Accept: "application/json" } });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      payload = await res.json();
    } catch (err) {
      status.textContent = `読み込みに失敗しました: ${err.message}`;
      return;
    }
    const elements = payload.elements || [];
    if (!elements.length) {
      status.textContent = "表示するものがありません";
      return;
    }
    const cy = window.cytoscape({
      container: root.querySelector(".graph-canvas"),
      elements,
      style: graphStyle(),
      minZoom: 0.15,
      maxZoom: 3,
    });
    scaleTogether(cy);
    cy.layout(layoutOptions(root.dataset.layout, cy)).run();
    const nodes = cy.nodes().length;
    const edges = cy.edges().length;
    status.textContent = `ノード ${nodes} · 線 ${edges}` + (payload.truncated ? " · 上限で打ち切り" : "");

    cy.on("tap", "node, edge", (evt) => {
      const el = evt.target;
      showPanel(panel, el.data());
      cy.elements().addClass("faded");
      el.closedNeighborhood().union(el.connectedNodes()).removeClass("faded");
      if (el.isNode()) el.ancestors().removeClass("faded");
    });
    cy.on("tap", (evt) => {
      if (evt.target === cy) cy.elements().removeClass("faded");
    });
    // ダブルクリック（ダブルタップ）で詳細ページへ
    cy.on("dbltap", "node, edge", (evt) => {
      const href = evt.target.data("href");
      if (typeof href === "string" && href.startsWith("/") && !href.startsWith("//")) window.location.href = href;
    });
    root.querySelector("[data-graph-fit]").addEventListener("click", () => {
      cy.elements().removeClass("faded");
      cy.fit(undefined, 20);
    });
    DARK_QUERY.addEventListener("change", () => cy.style(graphStyle()));
  }

  function init() {
    for (const root of document.querySelectorAll("[data-graph-src]")) {
      const details = root.closest("details");
      // 閉じた details の中は大きさが 0 なので、開いたときに描く
      if (details && !details.open) {
        details.addEventListener("toggle", () => mount(root), { once: true });
      } else {
        mount(root);
      }
    }
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init);
  else init();
})();
