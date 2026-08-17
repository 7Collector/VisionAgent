import { useEffect, useMemo, useRef, useState } from "react";
import { listPackages, resolvePackageLabel } from "../api";
import { humanizePackage } from "../lib/packages";
import type { AppPackage } from "../types";
import { Avatar, Icon } from "../umbra";

interface Props {
  serial: string | null;
  value: string;
  label?: string;
  onChange: (packageId: string, label?: string) => void;
}

/** Searchable combobox over the device's launchable third-party packages.
 * Shows a humanized label immediately (no adb round-trip); resolves the
 * real app label lazily, once, for whichever package gets selected. Falls
 * back to manual entry when the target app isn't installed on the picked
 * device yet. */
export function AppCombobox({ serial, value, label, onChange }: Props) {
  const [packages, setPackages] = useState<AppPackage[]>([]);
  const [open, setOpen] = useState(false);
  const [query, setQuery] = useState("");
  const [manual, setManual] = useState(false);
  const [resolvedLabel, setResolvedLabel] = useState<string | undefined>(
    label || (value ? humanizePackage(value) : undefined),
  );
  const rootRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (label) setResolvedLabel(label);
  }, [label]);

  useEffect(() => {
    if (!serial) {
      setPackages([]);
      return;
    }
    listPackages(serial)
      .then(setPackages)
      .catch(() => setPackages([]));
  }, [serial]);

  useEffect(() => {
    function onDocClick(e: MouseEvent) {
      if (rootRef.current && !rootRef.current.contains(e.target as Node)) setOpen(false);
    }
    document.addEventListener("mousedown", onDocClick);
    return () => document.removeEventListener("mousedown", onDocClick);
  }, []);

  const filtered = useMemo(() => {
    const q = query.trim().toLowerCase();
    if (!q) return packages;
    return packages.filter((p) => p.label.toLowerCase().includes(q) || p.package_id.toLowerCase().includes(q));
  }, [packages, query]);

  const select = (pkg: AppPackage) => {
    onChange(pkg.package_id, pkg.label);
    setResolvedLabel(pkg.label);
    setOpen(false);
    setQuery("");
    if (serial) {
      resolvePackageLabel(serial, pkg.package_id)
        .then((real) => setResolvedLabel(real.label))
        .catch(() => {});
    }
  };

  if (manual) {
    return (
      <div className="u-field">
        <label className="u-label" htmlFor="app-manual">
          App package
        </label>
        <input
          id="app-manual"
          className="u-input"
          placeholder="com.example.app"
          value={value}
          onChange={(e) => onChange(e.target.value)}
        />
        <button type="button" className="app-combobox-manual-link" onClick={() => setManual(false)}>
          Pick from installed apps instead
        </button>
      </div>
    );
  }

  return (
    <div className="u-field">
      <span className="u-label">App under test</span>
      <div className="app-combobox" ref={rootRef}>
        <div className="app-combobox-chip" onClick={() => setOpen((o) => !o)}>
          <Avatar name={resolvedLabel || value || "?"} size={24} variant="accent" />
          <div style={{ flex: 1, minWidth: 0 }}>
            <div className="app-combobox-chip-label">{resolvedLabel || (value ? value : "Select an app")}</div>
            {value && <div className="app-combobox-chip-id">{value}</div>}
          </div>
          <Icon name={open ? "chevron-up" : "chevron-down"} size={14} />
        </div>
        {open && (
          <div className="app-combobox-panel">
            <input
              autoFocus
              className="u-input app-combobox-search"
              placeholder={serial ? "Search installed apps…" : "Select a device first"}
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              disabled={!serial}
            />
            {filtered.map((pkg) => (
              <button
                type="button"
                key={pkg.package_id}
                className="app-combobox-option"
                onClick={() => select(pkg)}
              >
                <Avatar name={pkg.label} size={20} />
                {pkg.label}
                <span className="app-combobox-option-id">{pkg.package_id}</span>
              </button>
            ))}
            {serial && filtered.length === 0 && (
              <div className="app-combobox-option" style={{ cursor: "default" }}>
                No matching apps.
              </div>
            )}
          </div>
        )}
      </div>
      <button type="button" className="app-combobox-manual-link" onClick={() => setManual(true)}>
        Enter a package id manually
      </button>
      <span className="u-hint">
        {serial ? "Third-party apps installed on the selected device." : "Select a device to pick from installed apps."}
      </span>
    </div>
  );
}
