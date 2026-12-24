import React, { useEffect, useState } from "react";
import ConfigScopeToggle from "@/components/ConfigScopeToggle";
import { ConnectorCards } from "@/pages/setup/ConnectorSourcesCard";

// The Data Sources page: one card per connector type, all built from the
// connector definitions the server lists (GET /ui/{graph}/connector-types).
const DataSourcesConfig: React.FC = () => {
  const [selectedGraph, setSelectedGraph] = useState(
    sessionStorage.getItem("selectedGraph") || ""
  );
  const [availableGraphs, setAvailableGraphs] = useState<string[]>([]);

  useEffect(() => {
    const creds = sessionStorage.getItem("auth");
    if (!creds) return;
    fetch("/ui/list_graphs", { headers: { Authorization: creds } })
      .then((response) => (response.ok ? response.json() : null))
      .then((data) => {
        const graphs = Array.isArray(data?.graphs)
          ? data.graphs
          : Array.isArray(data)
            ? data
            : [];
        setAvailableGraphs(graphs);
        if (!selectedGraph && graphs.length) setSelectedGraph(graphs[0]);
      })
      .catch(() => {});
  }, []);

  useEffect(() => {
    const syncSelectedGraph = () =>
      setSelectedGraph(sessionStorage.getItem("selectedGraph") || "");
    window.addEventListener("graphrag:selectedGraph", syncSelectedGraph);
    return () =>
      window.removeEventListener("graphrag:selectedGraph", syncSelectedGraph);
  }, []);

  return (
    <div className="p-8">
      <div className="max-w-7xl mx-auto">
        <div className="mb-8">
          <h1 className="text-2xl font-bold text-black dark:text-white mb-2">
            Data sources
          </h1>
          <p className="text-sm text-gray-600 dark:text-[#D9D9D9]">
            Connect, configure, ingest, and monitor external sources for the
            selected knowledge graph.
          </p>
        </div>

        <ConfigScopeToggle
          graphOnly
          configScope="graph"
          selectedGraph={selectedGraph}
          availableGraphs={availableGraphs}
          onScopeChange={() => {}}
          onGraphChange={(graph) => {
            setSelectedGraph(graph);
            sessionStorage.setItem("selectedGraph", graph);
            window.dispatchEvent(new Event("graphrag:selectedGraph"));
          }}
        />

        <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-6">
          <ConnectorCards graph={selectedGraph} />
        </div>
      </div>
    </div>
  );
};

export default DataSourcesConfig;
