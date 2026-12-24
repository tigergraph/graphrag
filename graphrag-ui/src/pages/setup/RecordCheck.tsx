import React, { useState } from "react";
import { Loader2 } from "lucide-react";
import { Button } from "@/components/ui/button";
import type { RecordCheckResult } from "@/types/dataSources";

/** Reads a few records of a source and shows what an ingest would store. */
export const RecordCheck: React.FC<{ url: string; nouns: string; disabled?: boolean }> = ({ url, nouns, disabled }) => {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [result, setResult] = useState<RecordCheckResult | null>(null);

  const run = async () => {
    setBusy(true);
    setError("");
    setResult(null);
    try {
      const response = await fetch(url, {
        method: "POST",
        headers: { Authorization: sessionStorage.getItem("auth") || "" },
      });
      const data = await response.json().catch(() => null);
      if (!response.ok || !data) {
        throw new Error(typeof data?.detail === "string" ? data.detail : `The check failed (${response.status}).`);
      }
      setResult(data);
    } catch (exc: any) {
      setError(exc.message);
    } finally {
      setBusy(false);
    }
  };

  const links = Object.entries(result?.edges || {}).filter(([, found]) => found > 0);
  return (
    <div className="w-full">
      <div className="flex flex-wrap items-center gap-3">
        <Button variant="outline" size="sm" onClick={run} disabled={disabled || busy}>
          {busy && <Loader2 className="h-4 w-4 mr-2 animate-spin" />}
          Check a few {nouns}
        </Button>
        <span className="text-xs text-gray-500 dark:text-gray-400">Shows what an ingest would store. Nothing is written.</span>
      </div>
      {error && (
        <p role="alert" className="mt-3 text-sm text-red-600 dark:text-red-400 whitespace-pre-wrap">
          {error}
        </p>
      )}
      {result && (
        <div className="mt-3 space-y-3 text-sm text-black dark:text-white">
          <p>
            {result.records_read} {nouns} read
            {links.length > 0 && ` · links: ${links.map(([name, found]) => `${name} (${found})`).join(", ")}`}
          </p>
          {result.problems.length > 0 && (
            <ul role="alert" className="list-disc pl-5 text-red-600 dark:text-red-400">
              {result.problems.map((text) => (
                <li key={text}>{text}</li>
              ))}
            </ul>
          )}
          {result.notes.length > 0 && (
            <ul className="list-disc pl-5 text-gray-600 dark:text-gray-400">
              {result.notes.map((text) => (
                <li key={text}>{text}</li>
              ))}
            </ul>
          )}
          {result.types
            .filter((type) => type.count > 0)
            .map((type) => (
              <details key={type.name} className="rounded-md border border-gray-200 dark:border-[#3D3D3D]">
                <summary className="cursor-pointer select-none px-3 py-2 font-medium">
                  {type.name} <span className="font-normal text-gray-600 dark:text-gray-400">· {type.count} found</span>
                </summary>
                <dl className="grid grid-cols-[minmax(0,10rem)_minmax(0,1fr)] gap-x-4 gap-y-1 px-3 pb-3 text-xs">
                  {Object.entries(type.attributes || {}).map(([name, value]) => (
                    <React.Fragment key={name}>
                      <dt className="text-gray-600 dark:text-gray-400">{name}</dt>
                      <dd className="break-words">{typeof value === "string" ? value : JSON.stringify(value)}</dd>
                    </React.Fragment>
                  ))}
                  {type.text && (
                    <>
                      <dt className="text-gray-600 dark:text-gray-400">Searchable text</dt>
                      <dd className="whitespace-pre-wrap break-words">{type.text}</dd>
                    </>
                  )}
                </dl>
              </details>
            ))}
        </div>
      )}
    </div>
  );
};
