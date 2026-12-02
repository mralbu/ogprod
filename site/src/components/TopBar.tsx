import { Search, X } from "lucide-react";
import { type KeyboardEvent, useCallback, useEffect, useMemo, useRef, useState } from "react";
import { loadSearchIndex } from "../lib/dataClient";
import {
  formatCountryName,
  formatSourceDisplayName,
  formatSourceOptionLabel,
  hasCountryCodeInLabel,
  SOURCE_PILL_MAX,
} from "../lib/sourceLabels";
import { convertRate, formatCompactNumber, UNIT_SYSTEMS, unitLabelFor } from "../lib/units";
import type { SearchEntry, SourceFilter, SourceMeta, UnitSystem } from "../types/data";

interface TopBarProps {
  sources: SourceMeta[];
  activeSource: SourceFilter;
  onSelectSource: (source: SourceFilter) => void;
  unitSystem: UnitSystem;
  onChangeUnits: (units: UnitSystem) => void;
  onSelectSearchEntry: (entry: SearchEntry) => void;
}

interface IndexedSearchEntry {
  entry: SearchEntry;
  n: string;
  id: string;
  f: string;
  b: string;
}

interface CountrySearchResult {
  t: "country";
  s: string;
  id: string;
  n: string;
}

type TopBarSearchResult = SearchEntry | CountrySearchResult;

const MAX_SEARCH_RESULTS = 14;
const SEARCH_LISTBOX_ID = "global-search-listbox";

const BADGE_LABELS: Record<SearchEntry["t"], string> = {
  field: "FIELD",
  facility: "FPSO / FAC",
  well: "WELL",
};

const BADGE_CLASSES: Record<SearchEntry["t"], string> = {
  field: "bg-amber-50 text-amber-800 border-amber-200",
  facility: "bg-sky-50 text-sky-800 border-sky-200",
  well: "bg-slate-100 text-slate-700 border-slate-200",
};

function indexSearchEntries(entries: readonly SearchEntry[]): IndexedSearchEntry[] {
  return entries.map((entry) => ({
    entry,
    n: entry.n.toLowerCase(),
    id: entry.id.toLowerCase(),
    f: entry.f ? entry.f.toLowerCase() : "",
    b: entry.b ? entry.b.toLowerCase() : "",
  }));
}

export function TopBar({
  sources,
  activeSource,
  onSelectSource,
  unitSystem,
  onChangeUnits,
  onSelectSearchEntry,
}: TopBarProps) {
  const [query, setQuery] = useState("");
  const [open, setOpen] = useState(false);
  const [activeIndex, setActiveIndex] = useState(-1);
  const [index, setIndex] = useState<IndexedSearchEntry[] | null>(null);
  const [loadingIndex, setLoadingIndex] = useState(false);
  const [indexError, setIndexError] = useState(false);
  const boxRef = useRef<HTMLDivElement>(null);
  const searchInputRef = useRef<HTMLInputElement>(null);

  const ensureIndex = () => {
    if (index !== null || loadingIndex) return;
    setLoadingIndex(true);
    setIndexError(false);
    void loadSearchIndex()
      .then((entries) => {
        setIndex(indexSearchEntries(entries));
      })
      .catch(() => {
        // Leave index null so next focus or Retry button retries cleanly after transient errors.
        setIndexError(true);
      })
      .finally(() => {
        setLoadingIndex(false);
      });
  };

  const goHome = useCallback(() => {
    onSelectSource(null);
    setQuery("");
    setOpen(false);
    setActiveIndex(-1);
  }, [onSelectSource]);

  useEffect(() => {
    const onDocClick = (e: MouseEvent) => {
      if (boxRef.current && !boxRef.current.contains(e.target as Node)) {
        setOpen(false);
      }
    };
    document.addEventListener("mousedown", onDocClick);
    return () => document.removeEventListener("mousedown", onDocClick);
  }, []);

  useEffect(() => {
    const onDocKeyDown = (e: globalThis.KeyboardEvent) => {
      if (e.defaultPrevented) return;
      if (e.key === "Home" && e.ctrlKey && !e.metaKey && !e.altKey && !e.shiftKey) {
        e.preventDefault();
        goHome();
        return;
      }
      if (e.key !== "/" || e.ctrlKey || e.metaKey || e.altKey) return;
      const target = e.target;
      const isSearchInput = target === searchInputRef.current;
      if (
        !isSearchInput &&
        target instanceof HTMLElement &&
        (target.isContentEditable ||
          target.closest('input, textarea, select, [contenteditable="true"]'))
      ) {
        return;
      }
      e.preventDefault();
      setQuery("");
      setActiveIndex(-1);
      setOpen(true);
      searchInputRef.current?.focus();
    };
    document.addEventListener("keydown", onDocKeyDown);
    return () => document.removeEventListener("keydown", onDocKeyDown);
  }, [goHome]);

  const results = useMemo(() => {
    if (!index) return [];
    const q = query.trim().toLowerCase();
    const matches: TopBarSearchResult[] = [];
    if (q) {
      for (const source of sources) {
        const label = formatSourceOptionLabel(source, sources);
        if (
          label.toLowerCase().includes(q) ||
          source.id.toLowerCase().includes(q) ||
          source.country.toLowerCase().includes(q)
        ) {
          matches.push({ t: "country", s: source.id, id: source.id, n: label });
          if (matches.length >= MAX_SEARCH_RESULTS) return matches;
        }
      }
    }
    for (let i = 0; i < index.length; i += 1) {
      const item = index[i];
      if (
        !q ||
        item.n.includes(q) ||
        item.id.includes(q) ||
        (item.f && item.f.includes(q)) ||
        (item.b && item.b.includes(q))
      ) {
        matches.push(item.entry);
        if (matches.length >= MAX_SEARCH_RESULTS) break;
      }
    }
    return matches;
  }, [index, query, sources]);

  useEffect(() => {
    setActiveIndex((prev) => (results.length === 0 ? -1 : Math.min(prev, results.length - 1)));
  }, [results]);

  const selectResult = (entry: TopBarSearchResult) => {
    if (entry.t === "country") {
      onSelectSource(entry.s);
    } else {
      onSelectSearchEntry(entry);
    }
    setOpen(false);
    setActiveIndex(-1);
    setQuery(entry.n);
  };

  const handleSearchKeyDown = (e: KeyboardEvent<HTMLInputElement>) => {
    if (e.key === "Escape") {
      setOpen(false);
      setActiveIndex(-1);
      e.currentTarget.blur();
      return;
    }
    if (!open && (e.key === "ArrowDown" || e.key === "ArrowUp")) {
      ensureIndex();
      setOpen(true);
      if (results.length > 0) setActiveIndex(0);
      e.preventDefault();
      return;
    }
    if (!open || results.length === 0) return;
    if (e.key === "ArrowDown") {
      e.preventDefault();
      setActiveIndex((prev) => (prev + 1) % results.length);
    } else if (e.key === "ArrowUp") {
      e.preventDefault();
      setActiveIndex((prev) => (prev <= 0 ? results.length - 1 : prev - 1));
    } else if (e.key === "Enter") {
      const chosen = activeIndex >= 0 ? results[activeIndex] : results[0];
      if (chosen) {
        e.preventDefault();
        selectResult(chosen);
      }
    }
  };

  const useDropdown = sources.length > SOURCE_PILL_MAX;
  const activeOptionId =
    open && activeIndex >= 0 && results[activeIndex]
      ? `global-search-option-${activeIndex}`
      : undefined;

  return (
    <header className="sticky top-0 z-30 flex flex-wrap items-center justify-between gap-3 border-b border-slate-200 bg-white px-4 py-2.5 shadow-[0_1px_2px_rgba(15,23,42,0.04)]">
      <div className="flex items-center gap-4">
        <a
          href={window.location.pathname}
          aria-label="Go to ogprod overview"
          aria-keyshortcuts="Control+Home"
          onClick={(e) => {
            if (e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
            e.preventDefault();
            goHome();
          }}
          className="flex items-center gap-2.5 rounded-md focus:outline-none focus-visible:ring-2 focus-visible:ring-cyan-700"
        >
          <div className="flex h-7 w-7 items-center justify-center rounded-md bg-slate-900 text-xs font-bold tracking-tight text-white">
            OG
          </div>
          <div>
            <h1 className="text-sm font-semibold tracking-tight text-slate-900 leading-none">
              ogprod
            </h1>
            <p className="mt-0.5 text-[11px] text-slate-500 leading-none">
              Public Oil &amp; Gas Explorer
            </p>
          </div>
        </a>

        {useDropdown ? (
          <label className="flex items-center gap-1.5 text-xs text-slate-500">
            <span className="hidden sm:inline">Source</span>
            <select
              id="source-select"
              aria-label="Data sources"
              value={activeSource ?? "__all__"}
              onChange={(e) =>
                onSelectSource(e.target.value === "__all__" ? null : e.target.value)
              }
              className="rounded-lg border border-slate-200 bg-slate-50 px-2.5 py-1.5 text-xs font-medium text-slate-900 focus:border-cyan-700 focus:bg-white focus:outline-none"
            >
              <option value="__all__">All</option>
              {sources.map((src) => (
                <option key={src.id} value={src.id}>
                  {formatSourceOptionLabel(src, sources)}
                </option>
              ))}
            </select>
          </label>
        ) : (
          <nav
            aria-label="Data sources"
            className="flex flex-wrap items-center rounded-lg border border-slate-200 bg-slate-50 p-0.5"
          >
            <button
              id="source-btn-all"
              type="button"
              aria-pressed={activeSource === null}
              onClick={() => onSelectSource(null)}
              className={`rounded-md px-2.5 py-1 text-xs font-medium transition-colors ${
                activeSource === null
                  ? "bg-white text-slate-900 shadow-xs"
                  : "text-slate-600 hover:text-slate-900"
              }`}
            >
              All
            </button>
            {sources.map((src) => {
              const display = formatSourceDisplayName(src, sources);
              const showCode =
                Boolean(src.country_code) && !hasCountryCodeInLabel(display, src.country_code);
              return (
                <button
                  id={`source-btn-${src.id}`}
                  key={src.id}
                  type="button"
                  aria-pressed={activeSource === src.id}
                  onClick={() => onSelectSource(src.id)}
                  className={`rounded-md px-2.5 py-1 text-xs font-medium transition-colors ${
                    activeSource === src.id
                      ? "bg-white text-slate-900 shadow-xs"
                      : "text-slate-600 hover:text-slate-900"
                  }`}
                >
                  <span>{display}</span>
                  {showCode && (
                    <span className="ml-1 text-[10px] font-normal text-slate-400">
                      {src.country_code}
                    </span>
                  )}
                </button>
              );
            })}
          </nav>
        )}
      </div>

      <div className="flex flex-1 items-center justify-end gap-3 sm:flex-initial">
        <div ref={boxRef} className="relative w-full max-w-xs sm:w-72">
          <Search className="pointer-events-none absolute left-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-slate-400" />
          <input
            ref={searchInputRef}
            id="global-search-input"
            type="text"
            role="combobox"
            aria-label="Search countries, fields, FPSOs, and wells"
            aria-keyshortcuts="/"
            aria-expanded={open}
            aria-controls={SEARCH_LISTBOX_ID}
            aria-autocomplete="list"
            aria-activedescendant={activeOptionId}
            value={query}
            onFocus={() => {
              ensureIndex();
              setOpen(true);
            }}
            onChange={(e) => {
              ensureIndex();
              setQuery(e.target.value);
              setActiveIndex(-1);
              setOpen(true);
            }}
            onKeyDown={handleSearchKeyDown}
            placeholder="Search…"
            className="w-full rounded-lg border border-slate-200 bg-slate-50 py-1.5 pl-8 pr-7 text-xs text-slate-900 placeholder:text-slate-400 focus:border-cyan-700 focus:bg-white focus:outline-none"
          />
          {!query && (
            <kbd
              aria-hidden="true"
              className="pointer-events-none absolute right-2.5 top-1/2 hidden -translate-y-1/2 text-[11px] text-slate-400 sm:block"
            >
              /
            </kbd>
          )}
          {query && (
            <button
              type="button"
              aria-label="Clear search"
              onClick={() => {
                setQuery("");
                setActiveIndex(-1);
              }}
              className="absolute right-2 top-1/2 -translate-y-1/2 text-slate-400 hover:text-slate-600"
            >
              <X className="h-3.5 w-3.5" />
            </button>
          )}

          {open && (
            <div
              id={SEARCH_LISTBOX_ID}
              role="listbox"
              aria-label="Search results"
              className="absolute left-0 right-0 top-full z-40 mt-1.5 max-h-80 overflow-y-auto rounded-lg border border-slate-200 bg-white py-1 shadow-lg"
            >
              {loadingIndex ? (
                <div role="status" aria-live="polite" className="px-3 py-2.5 text-xs text-slate-500">
                  Loading search index…
                </div>
              ) : indexError ? (
                <div
                  role="alert"
                  className="flex items-center justify-between gap-2 px-3 py-2.5 text-xs text-red-700"
                >
                  <span>Unable to load search index.</span>
                  <button
                    type="button"
                    onClick={() => ensureIndex()}
                    className="rounded border border-red-200 bg-red-50 px-2 py-0.5 text-[11px] font-medium text-red-800 hover:bg-red-100"
                  >
                    Retry
                  </button>
                </div>
              ) : results.length === 0 ? (
                <div role="status" aria-live="polite" className="px-3 py-2.5 text-xs text-slate-500">
                  No matching countries or entities.
                </div>
              ) : (
                results.map((entry, idx) => (
                  <button
                    id={`global-search-option-${idx}`}
                    key={`${entry.t}:${entry.s}:${entry.id}`}
                    type="button"
                    role="option"
                    aria-selected={idx === activeIndex}
                    onMouseEnter={() => setActiveIndex(idx)}
                    onClick={() => selectResult(entry)}
                    className={`flex w-full items-center justify-between gap-2 px-3 py-1.5 text-left ${
                      idx === activeIndex ? "bg-slate-100" : "hover:bg-slate-50"
                    }`}
                  >
                    <div className="min-w-0">
                      <div className="flex items-center gap-1.5">
                        <span
                          className={`inline-block shrink-0 rounded border px-1 py-0.5 text-[9px] font-semibold tracking-wider ${
                            entry.t === "country"
                              ? "bg-emerald-50 text-emerald-800 border-emerald-200"
                              : BADGE_CLASSES[entry.t]
                          }`}
                        >
                          {entry.t === "country" ? "COUNTRY" : BADGE_LABELS[entry.t]}
                        </span>
                        <span className="truncate text-xs font-medium text-slate-900">
                          {entry.n}
                        </span>
                      </div>
                      <div className="mt-0.5 truncate text-[11px] text-slate-500">
                        {entry.t === "country" ? (
                          "Switch to country overview"
                        ) : (
                          <>
                            {formatCountryName(entry.s, sources)}
                            {entry.b ? ` · ${entry.b}` : ""}
                            {entry.f && entry.t !== "field" ? ` · ${entry.f}` : ""}
                          </>
                        )}
                      </div>
                    </div>
                    {entry.t !== "country" && entry.lo !== undefined && entry.lo > 0 && (
                      <span className="font-tabular shrink-0 text-[11px] text-slate-600">
                        {formatCompactNumber(convertRate(entry.lo, "oil_prod", unitSystem), 1)}{" "}
                        {unitLabelFor("oil_prod", unitSystem)}
                      </span>
                    )}
                  </button>
                ))
              )}
            </div>
          )}
        </div>

        <label className="flex items-center gap-1.5 text-xs text-slate-500">
          <span className="hidden md:inline">Units</span>
          <select
            id="unit-system-select"
            aria-label="Units"
            value={unitSystem}
            onChange={(e) => onChangeUnits(e.target.value as UnitSystem)}
            className="rounded-lg border border-slate-200 bg-white px-2.5 py-1.5 text-xs font-medium text-slate-800 focus:border-cyan-700 focus:outline-none"
          >
            {UNIT_SYSTEMS.map((u) => (
              <option key={u.id} value={u.id}>
                {u.label}
              </option>
            ))}
          </select>
        </label>
      </div>
    </header>
  );
}
