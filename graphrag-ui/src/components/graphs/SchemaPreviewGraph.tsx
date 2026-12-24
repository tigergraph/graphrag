import { useEffect, useMemo, useRef, useState } from "react";
import { GraphCanvas, darkTheme, lightTheme, type Theme } from "reagraph";
import type { SchemaChange, SchemaPreview } from "@/types/dataSources";

/** Fill colors per change; existing types stay quiet so new ones stand out. */
const FILL: Record<SchemaChange, string> = {
  new: "#22C55E",
  extended: "#F59E0B",
  exists: "#9CA3AF",
};

const LEGEND: [SchemaChange, string][] = [
  ["new", "New"],
  ["extended", "Adds to existing"],
  ["exists", "Already on graph"],
];

const RANK: Record<SchemaChange, number> = { exists: 0, extended: 1, new: 2 };

const stronger = (a: SchemaChange, b: SchemaChange) => (RANK[a] >= RANK[b] ? a : b);

/**
 * The connector's schema as a graph: vertex types are nodes, edge pairs are
 * arrows, colored by what installing changes. Edges between the same two
 * types are drawn as one arrow; an edge from a type to itself is listed on
 * the node.
 */
export function SchemaPreviewGraph({ preview }: { preview: SchemaPreview }) {
  const ref = useRef<any>(null);
  const [selected, setSelected] = useState<string | null>(null);
  const dark = document.documentElement.classList.contains("dark");

  const { nodes, edges, details } = useMemo(() => {
    const states = new Map<string, SchemaChange>();
    const details = new Map<string, string[]>();
    for (const vertex of preview.vertices) {
      states.set(vertex.name, vertex.state);
      details.set(vertex.name, [
        vertex.state === "extended"
          ? `Adds attributes: ${vertex.adds.join(", ")}`
          : `Attributes: ${vertex.attributes.map((a) => a.name).join(", ") || "none"}`,
      ]);
    }
    const loops = new Map<string, { name: string; state: SchemaChange }[]>();
    const arrows = new Map<string, { source: string; target: string; names: string[]; state: SchemaChange }>();
    for (const edge of preview.edges) {
      const added = new Set(edge.adds);
      for (const pair of edge.pairs) {
        for (const end of [pair.from, pair.to]) {
          if (!states.has(end)) states.set(end, "exists");
        }
        const state: SchemaChange =
          edge.state === "extended" ? (added.has(`${pair.from} -> ${pair.to}`) ? "new" : "exists") : edge.state;
        if (pair.from === pair.to) {
          loops.set(pair.from, [...(loops.get(pair.from) || []), { name: edge.name, state }]);
          continue;
        }
        const key = `${pair.from}\u0000${pair.to}`;
        const arrow = arrows.get(key) || { source: pair.from, target: pair.to, names: [], state: "exists" as SchemaChange };
        arrow.names.push(edge.name);
        arrow.state = stronger(arrow.state, state);
        arrows.set(key, arrow);
      }
    }
    const nodes = [...states.entries()].map(([name, state]) => {
      const own = loops.get(name) || [];
      const loopState = own.reduce<SchemaChange>((current, loop) => stronger(current, loop.state), "exists");
      if (own.length) {
        details.set(name, [...(details.get(name) || []), `To itself: ${own.map((loop) => loop.name).join(", ")}`]);
      }
      return {
        id: name,
        label: name,
        subLabel: own.length ? `↻ ${own.map((loop) => loop.name).join(", ")}` : undefined,
        fill: FILL[stronger(state, loopState === "new" && state === "exists" ? "extended" : "exists")],
      };
    });
    const edges = [...arrows.values()].map((arrow, index) => ({
      id: `e${index}`,
      source: arrow.source,
      target: arrow.target,
      label: arrow.names.join(" · "),
      fill: FILL[arrow.state],
    }));
    return { nodes, edges, details };
  }, [preview]);

  // Center the schema once the layout has settled.
  useEffect(() => {
    const timer = window.setTimeout(() => ref.current?.centerGraph(), 900);
    return () => window.clearTimeout(timer);
  }, [nodes, edges]);

  const theme = useMemo((): Theme => {
    const base = dark ? darkTheme : lightTheme;
    return {
      ...base,
      canvas: { ...base.canvas, background: dark ? "#1F1F1F" : "#FFFFFF" },
      node: {
        ...base.node,
        label: { ...base.node.label, color: dark ? "#FFFFFF" : "#111827", stroke: dark ? "#1F1F1F" : "#FFFFFF" },
        subLabel: { activeColor: base.node.label.activeColor, ...base.node.subLabel, color: dark ? "#D1D5DB" : "#4B5563", stroke: dark ? "#1F1F1F" : "#FFFFFF" },
      },
      edge: {
        ...base.edge,
        label: { ...base.edge.label, color: dark ? "#D1D5DB" : "#374151", stroke: dark ? "#1F1F1F" : "#FFFFFF", fontSize: 5 },
      },
    };
  }, [dark]);

  return (
    <div>
      <div className="flex flex-wrap items-center gap-4 text-xs text-gray-600 dark:text-gray-400 mb-2">
        {LEGEND.map(([state, text]) => (
          <span key={state} className="flex items-center gap-1.5">
            <span className="inline-block h-2.5 w-2.5 rounded-full" style={{ background: FILL[state] }} />
            {text}
          </span>
        ))}
        <span>Drag to move · scroll to zoom · click a type for its attributes</span>
        <button type="button" className="ml-auto underline" onClick={() => ref.current?.centerGraph()}>
          Re-center
        </button>
      </div>
      <div className="relative h-[520px] rounded-md border border-gray-200 dark:border-[#3D3D3D] overflow-hidden">
        <GraphCanvas
          ref={ref}
          nodes={nodes}
          edges={edges}
          theme={theme}
          layoutType="forceDirected2d"
          layoutOverrides={{ linkDistance: 140, nodeStrength: -600 }}
          defaultNodeSize={9}
          labelType="all"
          edgeLabelPosition="natural"
          edgeArrowPosition="end"
          edgeInterpolation="curved"
          draggable
          selections={selected ? [selected] : []}
          onNodeClick={(node) => setSelected(node.id)}
          onCanvasClick={() => setSelected(null)}
        />
      </div>
      {selected && (
        <div className="mt-2 text-xs text-gray-700 dark:text-gray-300">
          <span className="font-mono font-medium">{selected}</span>
          {(details.get(selected) || ["Already on this graph."]).map((line) => (
            <div key={line}>{line}</div>
          ))}
        </div>
      )}
    </div>
  );
}
