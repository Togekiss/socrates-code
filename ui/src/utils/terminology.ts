/**
 * Shared user-facing terminology constants and pluralization helpers for Codex.
 */

export const CODEX_SINGULAR = 'Codex';
export const CODEX_PLURAL = 'Codices';

/**
 * Returns the grammatically correct singular or irregular plural form for Codex.
 */
export function pluralizeCodex(count: number): string {
  return count === 1 ? CODEX_SINGULAR : CODEX_PLURAL;
}
