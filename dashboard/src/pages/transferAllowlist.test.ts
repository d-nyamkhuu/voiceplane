import { describe, expect, it } from "vitest";
import { parseTransferAllowlist, transferTargetAllowed } from "./transferAllowlist";

describe("parseTransferAllowlist", () => {
  it("accepts E.164, tel:, extensions, SIP URIs and prefixes; drops blanks and duplicates", () => {
    const { entries, errors } = parseTransferAllowlist(
      "+18005550100\n tel:+442071234567 \n\n2000, sip:support@pbx.example.com\n+1800*\n+18005550100"
    );
    expect(errors).toEqual([]);
    expect(entries).toEqual([
      "+18005550100",
      "tel:+442071234567",
      "2000",
      "sip:support@pbx.example.com",
      "+1800*"
    ]);
  });

  it("rejects a bare wildcard and malformed targets", () => {
    const { entries, errors } = parseTransferAllowlist("*\n+0123\nhttp://evil.example\n555 1234");
    expect(entries).toEqual([]);
    expect(errors).toHaveLength(4);
  });
});

describe("transferTargetAllowed", () => {
  it("matches exact entries and trailing-* prefixes only", () => {
    const list = ["+1800*", "sip:2000@pbx.local"];
    expect(transferTargetAllowed("+18005550100", list)).toBe(true);
    expect(transferTargetAllowed("sip:2000@pbx.local", list)).toBe(true);
    expect(transferTargetAllowed("+19005550100", list)).toBe(false);
    expect(transferTargetAllowed("sip:2001@pbx.local", list)).toBe(false);
    expect(transferTargetAllowed("+1", ["*"])).toBe(false);
  });
});
