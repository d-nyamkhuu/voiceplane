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
  canAdmin: boolean;
  isSystemAdmin: boolean;
  canManageRole: (targetRole: UserRole) => boolean;
  canRevokeApiKey: (keyRole: UserRole) => boolean;
}

export function getRoleCapabilities(role?: UserRole | null): RoleCapabilities {
  const effectiveRole: UserRole = role ?? "system_admin";
  const level = ROLE_LEVEL[effectiveRole] ?? 1;
  const isSystemAdmin = effectiveRole === "system_admin";
  const canAdmin = level >= ROLE_LEVEL.admin;
  const canOperate = level >= ROLE_LEVEL.operator;

  return {
    role: effectiveRole,
    level,
    isViewer: level < ROLE_LEVEL.operator,
    canOperate,
    canAdmin,
    isSystemAdmin,
    canManageRole: (targetRole: UserRole) => (ROLE_LEVEL[targetRole] ?? 99) <= level,
    canRevokeApiKey: (keyRole: UserRole) => canOperate && (ROLE_LEVEL[keyRole] ?? 99) <= level
  };
}
