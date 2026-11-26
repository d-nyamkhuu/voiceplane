// Client-side mirror of the gateway's call-transfer rules (voiceplane_common.models
// normalize_transfer_target + routes/public.transfer_target_allowed): a browser holding only a
// session token may transfer the call to these targets and nothing else.

const E164 = /^(?:tel:)?\+[1-9]\d{1,14}$/;
const EXTENSION = /^[\d*#]{2,15}$/;
const SIP_URI =
  /^sips?:[A-Za-z0-9._~+\-!$&'()*,=%]{1,64}@[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?(?::\d{1,5})?(?:;[A-Za-z0-9._-]+(?:=[A-Za-z0-9._-]+)?){0,8}$/;

export const MAX_TRANSFER_ALLOWLIST_ENTRIES = 100;

export function isValidTransferTarget(target: string): boolean {
  return E164.test(target) || EXTENSION.test(target) || SIP_URI.test(target);
}

export interface ParsedAllowlist {
  entries: string[];
  errors: string[];
}

/** One entry per line (or comma); blank lines and duplicates are dropped. */
export function parseTransferAllowlist(input: string): ParsedAllowlist {
  const entries: string[] = [];
  const errors: string[] = [];
  for (const raw of input.split(/[\n,]/)) {
    const entry = raw.trim();
    if (!entry || entries.includes(entry)) continue;
    // The gateway treats every entry ending in `*` as a prefix, so validate it as one.
    if (entry.endsWith("*")) {
      const prefix = entry.slice(0, -1);
      if (!prefix || /\s/.test(prefix) || prefix.length > 255) {
        errors.push(`"${entry}": a prefix entry needs a fixed prefix before the trailing *`);
        continue;
      }
    } else if (!isValidTransferTarget(entry)) {
      errors.push(`"${entry}": not an E.164 number, extension, or sip:/sips: URI`);
      continue;
    }
    entries.push(entry);
  }
  if (entries.length > MAX_TRANSFER_ALLOWLIST_ENTRIES) {
    errors.push(`At most ${MAX_TRANSFER_ALLOWLIST_ENTRIES} entries are allowed.`);
  }
  return { entries, errors };
}

/** Exact match, or prefix match for entries ending in `*` (same as the gateway). */
export function transferTargetAllowed(target: string, allowlist: string[]): boolean {
  return allowlist.some((raw) => {
    const entry = raw.trim();
    if (!entry) return false;
    if (entry.endsWith("*")) {
      const prefix = entry.slice(0, -1);
      return prefix.length > 0 && target.startsWith(prefix);
    }
    return target === entry;
  });
}
