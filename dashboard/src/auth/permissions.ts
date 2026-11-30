import type { UserRole } from "../api/client";

export const ROLE_LEVEL: Record<UserRole, number> = {
  viewer: 1,
  operator: 2,
  admin: 3,
  system_admin: 4
};

export interface RoleCapabilities {
  role: UserRole;
  level: number;
  isViewer: boolean;
  canOperate: boolean;
  canManageSip: boolean;
  canAdmin: boolean;
  isSystemAdmin: boolean;
  canManageRole: (targetRole: UserRole) => boolean;
  canRevokeApiKey: (keyRole: UserRole, keyType?: "public" | "private") => boolean;
}

export function getRoleCapabilities(role?: UserRole | null): RoleCapabilities {
  // Unknown/missing roles get the least privilege (UI only; the server enforces roles).
  const effectiveRole: UserRole = role && role in ROLE_LEVEL ? role : "viewer";
  const level = ROLE_LEVEL[effectiveRole] ?? 1;
  const isSystemAdmin = effectiveRole === "system_admin";
  const canAdmin = level >= ROLE_LEVEL.admin;
  const canOperate = level >= ROLE_LEVEL.operator;

  return {
    role: effectiveRole,
    level,
    isViewer: level < ROLE_LEVEL.operator,
    canOperate,
    canManageSip: canOperate,
    canAdmin,
    isSystemAdmin,
    canManageRole: (targetRole: UserRole) => (ROLE_LEVEL[targetRole] ?? 99) <= level,
    // Operators manage pk_ keys; sk_ keys need admin (as on creation).
    canRevokeApiKey: (keyRole: UserRole, keyType?: "public" | "private") =>
      (keyType === "private" ? canAdmin : canOperate) && (ROLE_LEVEL[keyRole] ?? 99) <= level
  };
}
