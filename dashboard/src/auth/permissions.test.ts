import { describe, expect, it } from "vitest";
import { getRoleCapabilities } from "./permissions";

describe("getRoleCapabilities", () => {
  it("gives unknown or missing roles the least privilege", () => {
    for (const role of [undefined, null, "root" as never]) {
      const caps = getRoleCapabilities(role);
      expect(caps.role).toBe("viewer");
      expect(caps.canOperate).toBe(false);
      expect(caps.canAdmin).toBe(false);
    }
  });

  it("never lets a role manage or revoke above its own level", () => {
    const admin = getRoleCapabilities("admin");
    expect(admin.canManageRole("operator")).toBe(true);
    expect(admin.canManageRole("admin")).toBe(true);
    expect(admin.canManageRole("system_admin")).toBe(false);
    expect(admin.canRevokeApiKey("system_admin")).toBe(false);
    expect(getRoleCapabilities("viewer").canRevokeApiKey("viewer")).toBe(false);
    const operator = getRoleCapabilities("operator");
    expect(operator.canRevokeApiKey("operator", "public")).toBe(true);
    expect(operator.canRevokeApiKey("viewer", "private")).toBe(false);
    expect(admin.canRevokeApiKey("operator", "private")).toBe(true);
  });
});
