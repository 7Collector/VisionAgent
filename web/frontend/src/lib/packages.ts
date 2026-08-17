const GENERIC_PACKAGE_SEGMENTS = new Set([
  "com",
  "org",
  "net",
  "io",
  "app",
  "android",
  "mobile",
  "inc",
  "co",
  "ltd",
  "the",
]);

/** Client-side mirror of AdbClient.humanize_package() -- e.g.
 * "com.acme.shop.android" -> "Shop". Used as an instant fallback label
 * before (or in lieu of) the real aapt2-resolved label from the backend. */
export function humanizePackage(packageId: string): string {
  const segments = packageId.split(".").filter((p) => p && !GENERIC_PACKAGE_SEGMENTS.has(p.toLowerCase()));
  if (segments.length === 0) return packageId;
  const last = segments[segments.length - 1];
  const spaced = last.replace(/(?<=[a-z0-9])(?=[A-Z])/g, " ").replace(/[_-]/g, " ").trim();
  if (!spaced) return packageId;
  return spaced.replace(/\w\S*/g, (w) => w[0].toUpperCase() + w.slice(1).toLowerCase());
}
