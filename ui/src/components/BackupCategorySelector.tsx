import React, { useMemo } from 'react';
import { AlertTriangle, X } from 'lucide-react';
import type { BackupCategory } from '../types';
import {
  buildKnownCategories,
  matchesCategoryOption,
  resolveCategoryChip,
  type CategoryOption,
} from '../utils/categories';

interface BackupCategorySelectorProps {
  backupId: string;
  isOffline?: boolean;
  isKeepMode: boolean;
  toggleKeepMode: (keep: boolean) => void;
  categoriesList: string[];
  addCategory: (cat: string) => void;
  removeCategory: (cat: string) => void;
  chatroomCategoriesList: string[];
  addChatroomCategory: (cat: string) => void;
  removeChatroomCategory: (cat: string) => void;
  eventCategoriesList?: string[];
  addEventCategory?: (cat: string) => void;
  removeEventCategory?: (cat: string) => void;
  serverCategories: { id: string; name: string }[] | null;
  backupCategories?: BackupCategory[];
  loadingCategories: boolean;
  categoriesError: string | null;
}

const selectStyle: React.CSSProperties = {
  flex: 1,
  padding: '0.45rem 0.65rem',
  background: 'var(--bg-tertiary)',
  border: '1px solid var(--border-color)',
  color: 'var(--text-primary)',
  borderRadius: 'var(--radius-sm)',
  fontSize: '0.875rem',
};

const dangerChipStyle: React.CSSProperties = {
  background: 'var(--danger-subtle)',
  border: '1px solid var(--danger-border)',
  color: 'var(--danger-text)',
};

export const BackupCategorySelector: React.FC<BackupCategorySelectorProps> = ({
  backupId,
  isOffline = false,
  isKeepMode,
  toggleKeepMode,
  categoriesList,
  addCategory,
  removeCategory,
  chatroomCategoriesList,
  addChatroomCategory,
  removeChatroomCategory,
  eventCategoriesList = [],
  addEventCategory,
  removeEventCategory,
  serverCategories,
  backupCategories,
  loadingCategories,
  categoriesError,
}) => {
  const knownCategories = useMemo(
    () => buildKnownCategories(serverCategories, backupCategories),
    [serverCategories, backupCategories]
  );

  const selectableCategories: CategoryOption[] = useMemo(() => {
    const map = new Map<string, CategoryOption>();
    for (const c of serverCategories || []) {
      map.set(c.id, c);
    }
    if (isOffline && backupCategories) {
      for (const bc of backupCategories) {
        if (!bc.is_deleted && !map.has(bc.id)) {
          map.set(bc.id, { id: bc.id, name: bc.name });
        }
      }
    }
    return Array.from(map.values());
  }, [serverCategories, backupCategories, isOffline]);

  const getAvailableCategories = (selected: string[]) =>
    selectableCategories.filter(
      cat => !matchesCategoryOption(cat, selected, knownCategories)
    );

  const availableFilterCategories = getAvailableCategories(categoriesList);
  const availableChatroomCategories = getAvailableCategories(chatroomCategoriesList);
  const availableEventCategories = getAvailableCategories(eventCategoriesList);

  const renderChip = (
    catRef: string,
    normalStyle: React.CSSProperties,
    onRemove: (ref: string) => void
  ) => {
    const chip = resolveCategoryChip(
      catRef,
      serverCategories,
      backupCategories,
      loadingCategories,
      categoriesError
    );
    const chipStyle = chip.isDeleted ? dangerChipStyle : normalStyle;
    return (
      <span
        key={catRef}
        title={chip.title}
        style={{
          ...chipStyle,
          padding: '0.25rem 0.5rem',
          borderRadius: 'var(--radius-sm)',
          fontSize: '0.82rem',
          display: 'inline-flex',
          alignItems: 'center',
          gap: '0.4rem',
        }}
      >
        {chip.isDeleted && <AlertTriangle size={12} style={{ flexShrink: 0 }} />}
        <span>{chip.label}</span>
        <X
          size={14}
          style={{ cursor: 'pointer', flexShrink: 0 }}
          aria-label={`Remove ${chip.label}`}
          onClick={() => onRemove(catRef)}
        />
      </span>
    );
  };

  return (
    <>
      {/* Categories Filter Mode (Keep vs Ignore) — hidden in Offline mode */}
      {!isOffline && (
        <div>
          <label style={{ display: 'block', marginBottom: '0.5rem', color: 'var(--text-secondary)', fontSize: '0.9rem' }}>
            Categories Filter Mode
          </label>
          <div style={{ display: 'flex', gap: '1rem', marginBottom: '0.5rem' }}>
            <label style={{ cursor: 'pointer', display: 'flex', alignItems: 'center', gap: '0.4rem' }}>
              <input
                type="radio"
                name={`catMode_${backupId}`}
                checked={!isKeepMode}
                onChange={() => toggleKeepMode(false)}
              />
              Ignore categories
            </label>
            <label style={{ cursor: 'pointer', display: 'flex', alignItems: 'center', gap: '0.4rem' }}>
              <input
                type="radio"
                name={`catMode_${backupId}`}
                checked={isKeepMode}
                onChange={() => toggleKeepMode(true)}
              />
              Keep only categories
            </label>
          </div>

          <div style={{ display: 'flex', gap: '0.5rem', marginBottom: '0.5rem' }}>
            {loadingCategories ? (
              <div style={{ color: 'var(--text-secondary)', fontSize: '0.85rem' }}>Loading categories...</div>
            ) : categoriesError ? (
              <div style={{ color: 'var(--danger)', fontSize: '0.85rem' }}>{categoriesError}</div>
            ) : selectableCategories.length > 0 ? (
              <select
                onChange={e => {
                  if (e.target.value) {
                    addCategory(e.target.value);
                    e.target.value = '';
                  }
                }}
                defaultValue=""
                style={selectStyle}
              >
                <option value="" disabled>-- Select a category to filter --</option>
                {availableFilterCategories.map(cat => (
                  <option key={cat.id} value={cat.id}>
                    {cat.name}
                  </option>
                ))}
              </select>
            ) : (
              <div style={{ color: 'var(--text-secondary)', fontSize: '0.85rem' }}>No categories found</div>
            )}
          </div>

          {categoriesList.length > 0 && (
            <div style={{ display: 'flex', flexWrap: 'wrap', gap: '0.5rem', marginTop: '0.5rem' }}>
              {categoriesList.map((cat: string) =>
                renderChip(
                  cat,
                  {
                    background: 'var(--bg-tertiary)',
                    border: '1px solid var(--border-color)',
                    color: 'var(--text-primary)',
                  },
                  removeCategory
                )
              )}
            </div>
          )}
        </div>
      )}

      {/* Roleplayed Chatroom Categories */}
      <div style={{ marginTop: '0.5rem' }}>
        <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'baseline', marginBottom: '0.25rem', flexWrap: 'wrap', gap: '0.35rem' }}>
          <label style={{ color: 'var(--text-secondary)', fontSize: '0.9rem' }}>
            Chatroom Categories
          </label>
          <span style={{ fontSize: '0.75rem', color: 'var(--text-secondary)' }}>
            Indexed as 6-hour inactivity chat sessions (mutually exclusive with Event categories)
          </span>
        </div>

        <div style={{ display: 'flex', gap: '0.5rem', marginBottom: '0.5rem' }}>
          {selectableCategories.length > 0 ? (
            <select
              onChange={e => {
                if (e.target.value) {
                  addChatroomCategory(e.target.value);
                  e.target.value = '';
                }
              }}
              defaultValue=""
              style={selectStyle}
            >
              <option value="" disabled>-- Select a chatroom category to add --</option>
              {availableChatroomCategories.map(cat => {
                const isEventCat = matchesCategoryOption(cat, eventCategoriesList, knownCategories);
                return (
                  <option key={cat.id} value={cat.id} disabled={isEventCat}>
                    {isEventCat ? `${cat.name} (Assigned to Events)` : cat.name}
                  </option>
                );
              })}
            </select>
          ) : (
            <div style={{ color: 'var(--text-secondary)', fontSize: '0.85rem' }}>
              {loadingCategories ? 'Loading categories...' : 'No categories available'}
            </div>
          )}
        </div>

        {chatroomCategoriesList.length > 0 && (
          <div style={{ display: 'flex', flexWrap: 'wrap', gap: '0.5rem', marginTop: '0.5rem' }}>
            {chatroomCategoriesList.map((cat: string) =>
              renderChip(
                cat,
                {
                  background: 'var(--accent-subtle)',
                  border: '1px solid var(--accent-border)',
                  color: 'var(--accent-light)',
                },
                removeChatroomCategory
              )
            )}
          </div>
        )}
      </div>

      {/* Roleplayed Event Categories */}
      {addEventCategory && removeEventCategory && (
        <div style={{ marginTop: '0.5rem' }}>
          <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'baseline', marginBottom: '0.25rem', flexWrap: 'wrap', gap: '0.35rem' }}>
            <label style={{ color: 'var(--text-secondary)', fontSize: '0.9rem' }}>
              Event Categories
            </label>
            <span style={{ fontSize: '0.75rem', color: 'var(--text-secondary)' }}>
              Kept in real categories with event-N slots &amp; indexed as server-wide events
            </span>
          </div>

          <div style={{ display: 'flex', gap: '0.5rem', marginBottom: '0.5rem' }}>
            {selectableCategories.length > 0 ? (
              <select
                onChange={e => {
                  if (e.target.value) {
                    addEventCategory(e.target.value);
                    e.target.value = '';
                  }
                }}
                defaultValue=""
                style={selectStyle}
              >
                <option value="" disabled>-- Select an event category to add --</option>
                {availableEventCategories.map(cat => {
                  const isChatroomCat = matchesCategoryOption(cat, chatroomCategoriesList, knownCategories);
                  return (
                    <option key={cat.id} value={cat.id} disabled={isChatroomCat}>
                      {isChatroomCat ? `${cat.name} (Assigned to Chatrooms)` : cat.name}
                    </option>
                  );
                })}
              </select>
            ) : (
              <div style={{ color: 'var(--text-secondary)', fontSize: '0.85rem' }}>
                {loadingCategories ? 'Loading categories...' : 'No categories available'}
              </div>
            )}
          </div>

          <div style={{ fontSize: '0.75rem', color: 'var(--text-muted)', marginTop: '-0.25rem', marginBottom: '0.35rem' }}>
            Chatroom Categories and Event Categories are mutually exclusive; remove a category from one role before assigning it to the other.
          </div>

          {eventCategoriesList.length > 0 && (
            <div style={{ display: 'flex', flexWrap: 'wrap', gap: '0.5rem', marginTop: '0.5rem' }}>
              {eventCategoriesList.map((cat: string) =>
                renderChip(
                  cat,
                  {
                    background: 'var(--badge-accent-bg, rgba(139, 92, 246, 0.15))',
                    border: '1px solid var(--badge-accent-border, rgba(139, 92, 246, 0.35))',
                    color: 'var(--accent-secondary)',
                  },
                  removeEventCategory
                )
              )}
            </div>
          )}
        </div>
      )}
    </>
  );
};
