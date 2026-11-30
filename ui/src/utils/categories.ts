import type { BackupCategory } from '../types';

export interface CategoryOption {
  id: string;
  name: string;
}

export interface ResolvedCategoryChip {
  ref: string;
  label: string;
  isDeleted: boolean;
  title: string;
}

export function stripCategoryPrefix(value: string): string {
  return value.replace(/^\d+#\s*/, '').trim();
}

export function normalizeCategoryRef(value: string): string {
  return stripCategoryPrefix(value).toLowerCase();
}

export function buildKnownCategories(
  serverCategories: CategoryOption[] | null,
  backupCategories?: BackupCategory[]
): CategoryOption[] {
  const map = new Map<string, CategoryOption>();
  for (const cat of serverCategories || []) {
    if (cat?.id) map.set(cat.id, { id: cat.id, name: cat.name });
  }
  for (const bc of backupCategories || []) {
    if (bc?.id && !map.has(bc.id)) {
      map.set(bc.id, { id: bc.id, name: bc.name });
    }
  }
  return Array.from(map.values());
}

export function matchesCategoryOption(
  cat: CategoryOption,
  refs: string[],
  knownCategories: CategoryOption[] = []
): boolean {
  const catId = cat.id.trim();
  const catNorm = normalizeCategoryRef(cat.name);

  for (const ref of refs) {
    const trimmed = ref.trim();
    if (!trimmed) continue;
    if (trimmed === catId) return true;
    const refNorm = normalizeCategoryRef(trimmed);
    if (refNorm && refNorm === catNorm) return true;

    const matchedKnown = knownCategories.find(
      k => k.id === trimmed || normalizeCategoryRef(k.name) === refNorm
    );
    if (
      matchedKnown &&
      (matchedKnown.id === catId || normalizeCategoryRef(matchedKnown.name) === catNorm)
    ) {
      return true;
    }
  }
  return false;
}

export function isCategoryRefInList(
  candidateRef: string,
  targetRefs: string[],
  knownCategories: CategoryOption[] = []
): boolean {
  const trimmed = candidateRef.trim();
  if (!trimmed) return false;

  const candNorm = normalizeCategoryRef(trimmed);
  const candKnown = knownCategories.find(
    c => c.id === trimmed || normalizeCategoryRef(c.name) === candNorm
  );
  const candIds = new Set([trimmed, ...(candKnown ? [candKnown.id] : [])]);
  const candNorms = new Set([
    candNorm,
    ...(candKnown ? [normalizeCategoryRef(candKnown.name)] : []),
  ]);

  return targetRefs.some(ref => {
    const refTrimmed = ref.trim();
    if (!refTrimmed) return false;
    const refNorm = normalizeCategoryRef(refTrimmed);
    if (candIds.has(refTrimmed) || (refNorm && candNorms.has(refNorm))) {
      return true;
    }
    const refKnown = knownCategories.find(
      c => c.id === refTrimmed || normalizeCategoryRef(c.name) === refNorm
    );
    if (!refKnown) return false;
    return (
      candIds.has(refKnown.id) ||
      candNorms.has(normalizeCategoryRef(refKnown.name))
    );
  });
}

export function resolveCategoryChip(
  catRef: string,
  serverCategories: CategoryOption[] | null,
  backupCategories: BackupCategory[] | undefined,
  loadingCategories: boolean,
  categoriesError: string | null
): ResolvedCategoryChip {
  const trimmed = catRef.trim();
  const norm = normalizeCategoryRef(trimmed);

  const liveMatch = serverCategories?.find(
    c => c.id === trimmed || normalizeCategoryRef(c.name) === norm
  );
  const storedMatch = backupCategories?.find(
    c => c.id === trimmed || normalizeCategoryRef(c.name) === norm
  );

  if (liveMatch) {
    return {
      ref: catRef,
      label: liveMatch.name,
      isDeleted: false,
      title: `Category ID: ${liveMatch.id}`,
    };
  }

  // Live categories loaded cleanly: any configured ref absent from live server categories is deleted/missing
  if (!loadingCategories && !categoriesError && serverCategories !== null) {
    if (storedMatch) {
      return {
        ref: catRef,
        label: `${storedMatch.name} (Deleted)`,
        isDeleted: true,
        title: `Deleted on Discord • Category ID: ${storedMatch.id}`,
      };
    }
    const label = /^\d{15,22}$/.test(trimmed)
      ? `Deleted Category (${trimmed})`
      : `${trimmed} (Deleted)`;
    return {
      ref: catRef,
      label,
      isDeleted: true,
      title: `Deleted on Discord • Category ID: ${trimmed}`,
    };
  }

  // Loading or Discord categories unavailable (e.g., offline archive on deleted server)
  if (storedMatch) {
    if (storedMatch.is_deleted) {
      return {
        ref: catRef,
        label: `${storedMatch.name} (Deleted)`,
        isDeleted: true,
        title: `Deleted on Discord • Category ID: ${storedMatch.id}`,
      };
    }
    return {
      ref: catRef,
      label: storedMatch.name,
      isDeleted: false,
      title: `Category ID: ${storedMatch.id}`,
    };
  }

  if (!loadingCategories && backupCategories !== undefined) {
    const label = /^\d{15,22}$/.test(trimmed)
      ? `Deleted Category (${trimmed})`
      : `${trimmed} (Deleted)`;
    return {
      ref: catRef,
      label,
      isDeleted: true,
      title: `Category not found • Category ID: ${trimmed}`,
    };
  }

  return {
    ref: catRef,
    label: /^\d{15,22}$/.test(trimmed) ? `Deleted Category (${trimmed})` : trimmed,
    isDeleted: false,
    title: `Category ID: ${trimmed}`,
  };
}
