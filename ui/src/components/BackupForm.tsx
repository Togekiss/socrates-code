import { useState, useEffect, useMemo } from 'react';
import { api, getErrorMessage } from '../api';
import { ChevronDown, ChevronRight, Info, Loader2 } from 'lucide-react';
import { BackupCategorySelector } from './BackupCategorySelector';
import { BackupFormModal, BackupStorageModeModalSection } from './BackupFormModal';
import { ArchiveBackupModal } from './ArchiveBackupModal';
import type {
  ArchiveBackupResponse,
  BackupCategory,
  BackupConfig,
  BackupInfo,
  GlobalConfig,
  ImportOptions,
  StorageMode,
  SyncStatus,
} from '../types';
import { buildKnownCategories, isCategoryRefInList } from '../utils/categories';
import { ROLE_LEVELS } from '../utils/rbac';

export const BackupForm = ({
  backupId,
  initialConfig,
  globalConfig,
  backupCategories,
  sameServerBackups = [],
  syncStatus,
  roleLevel,
  onStart,
  onCancel,
  onSave,
  onArchived,
  isModal = false,
}: {
  backupId: string;
  initialConfig: BackupConfig | null;
  globalConfig: GlobalConfig | null;
  backupCategories?: BackupCategory[];
  sameServerBackups?: BackupInfo[];
  syncStatus?: SyncStatus;
  roleLevel?: number;
  onStart?: (backupId?: string) => void;
  onCancel: () => void;
  onSave?: (savedConfig: BackupConfig) => void;
  onArchived?: (res: ArchiveBackupResponse) => void;
  isModal?: boolean;
}) => {
  const isNew = backupId === 'New Backup';

  const [config, setConfig] = useState<BackupConfig | null>(() => {
    const cfg = initialConfig || globalConfig;
    if (cfg && cfg.admin) {
      const normalizedMode: StorageMode =
        isNew && cfg.admin.storageMode === 'offline'
          ? 'backupless'
          : (cfg.admin.storageMode as StorageMode) || 'backupless';
      return {
        ...cfg,
        admin: {
          ...cfg.admin,
          backupName: cfg.admin.backupName || cfg.admin.serverName,
          storageMode: normalizedMode,
        },
      };
    }
    return cfg;
  });
  const [isSaving, setIsSaving] = useState(false);
  const [saveError, setSaveError] = useState<string | null>(null);
  const [showExtra, setShowExtra] = useState(false);
  const [showArchiveModal, setShowArchiveModal] = useState(false);
  const [serverCategories, setServerCategories] = useState<{ id: string; name: string }[] | null>(null);
  const [loadingCategories, setLoadingCategories] = useState(true);
  const [categoriesError, setCategoriesError] = useState<string | null>(null);
  const [matchBackupName, setMatchBackupName] = useState(isNew);
  const [allPaths, setAllPaths] = useState<string[]>([]);
  const [pathConflict, setPathConflict] = useState(false);

  // Selective Import state (New Backup only)
  const [importSourceId, setImportSourceId] = useState<string>('');
  const [importCharacters, setImportCharacters] = useState<boolean>(false);
  const [importWriters, setImportWriters] = useState<boolean>(false);
  const [importCuration, setImportCuration] = useState<boolean>(false);
  const [importRbac, setImportRbac] = useState<boolean>(false);

  useEffect(() => {
    if (initialConfig) {
      const cfg: BackupConfig = { ...initialConfig };
      if (cfg.admin) {
        const normalizedMode: StorageMode =
          isNew && cfg.admin.storageMode === 'offline'
            ? 'backupless'
            : (cfg.admin.storageMode as StorageMode) || 'backupless';
        cfg.admin = {
          ...cfg.admin,
          backupName: cfg.admin.backupName || cfg.admin.serverName,
          storageMode: normalizedMode,
        };
      }
      setConfig(cfg);
      setShowArchiveModal(false);
      setSaveError(null);
    }
  }, [initialConfig, isNew]);

  useEffect(() => {
    setImportSourceId('');
    setImportCharacters(false);
    setImportWriters(false);
    setImportCuration(false);
    setImportRbac(false);
  }, [backupId, initialConfig?.admin?.serverId]);

  useEffect(() => {
    api.getAllBackupPaths().then(res => setAllPaths(res.filter(Boolean))).catch(console.error);
  }, []);

  const admin = config?.admin || {};
  const currentPath = admin.path || 'Backups/' + (admin.backupName || admin.serverName || 'Unnamed').replace(/[^a-zA-Z0-9_-]/g, '_');

  useEffect(() => {
    if (matchBackupName) {
      const safe = 'Backups/' + (admin.backupName || admin.serverName || 'Unnamed').replace(/[^a-zA-Z0-9_-]/g, '_');
      if (admin.path !== safe) {
        setConfig((prev: BackupConfig | null) => ({ ...(prev || {}), admin: { ...(prev?.admin || {}), path: safe } }));
      }
    }
  }, [matchBackupName, admin.backupName, admin.serverName, admin.path]);

  useEffect(() => {
    setPathConflict(backupId === 'New Backup' && allPaths.some(p => p.toLowerCase() === currentPath.toLowerCase()));
  }, [currentPath, allPaths, backupId]);

  useEffect(() => {
    if (!admin.serverId) {
      setLoadingCategories(false);
      return;
    }
    setLoadingCategories(true);
    setCategoriesError(null);
    api
      .getServerCategories(admin.serverId)
      .then(res => {
        const stripCatPrefix = (val: string) => val.replace(/^\d+#\s*/, '').trim();
        if (Array.isArray(res)) {
          setServerCategories(
            res.map(cat =>
              typeof cat === 'object' && cat !== null && 'name' in cat
                ? { ...cat, name: stripCatPrefix(String((cat as { name?: unknown }).name ?? '')) }
                : cat
            )
          );
        } else if (typeof res === 'object' && res !== null) {
          setServerCategories(
            Object.entries(res).map(([id, name]) => ({
              id,
              name: stripCatPrefix(String(name)),
            }))
          );
        }
      })
      .catch((err: unknown) => {
        console.error(err);
        setCategoriesError('Failed to fetch server categories');
      })
      .finally(() => setLoadingCategories(false));
  }, [admin.serverId]);

  useEffect(() => {
    if (!serverCategories || serverCategories.length === 0) return;
    const nameToId = new Map<string, string>();
    for (const cat of serverCategories) {
      nameToId.set(cat.name.toLowerCase(), cat.id);
    }
    const normalizeList = (list?: string[]): string[] | undefined => {
      if (!list) return list;
      return Array.from(
        new Set(
          list.map(ref => {
            const stripped = ref.replace(/^\d+#\s*/, '').trim();
            return nameToId.get(ref.toLowerCase()) || nameToId.get(stripped.toLowerCase()) || ref;
          })
        )
      );
    };

    setConfig(prev => {
      if (!prev?.admin) return prev;
      const a = prev.admin;
      const nextKeep = normalizeList(a.categoriesToKeep);
      const nextIgnore = normalizeList(a.categoriesToIgnore);
      const nextChat = normalizeList(a.chatroomCategories);
      const nextEvent = normalizeList(a.eventCategories);

      const arraysEqual = (x?: string[], y?: string[]) =>
        x === y || (Boolean(x && y) && x!.length === y!.length && x!.every((v, i) => v === y![i]));

      if (
        arraysEqual(a.categoriesToKeep, nextKeep) &&
        arraysEqual(a.categoriesToIgnore, nextIgnore) &&
        arraysEqual(a.chatroomCategories, nextChat) &&
        arraysEqual(a.eventCategories, nextEvent)
      ) {
        return prev;
      }

      return {
        ...prev,
        admin: {
          ...a,
          categoriesToKeep: nextKeep,
          categoriesToIgnore: nextIgnore,
          chatroomCategories: nextChat,
          eventCategories: nextEvent,
        },
      };
    });
  }, [serverCategories, initialConfig]);

  const knownCategories = useMemo(
    () => buildKnownCategories(serverCategories, backupCategories),
    [serverCategories, backupCategories]
  );

  const currentStorageMode: StorageMode =
    admin.storageMode === 'full'
      ? 'full'
      : admin.storageMode === 'offline' && !isNew
      ? 'offline'
      : 'backupless';
  const isOffline = currentStorageMode === 'offline';

  const handleSaveOnly = async () => {
    if (!config) return;
    setIsSaving(true);
    setSaveError(null);
    try {
      await api.updateBackupConfig(backupId, config);
      if (onSave) onSave(config);
      else onCancel();
    } catch (err: unknown) {
      console.error('Failed to save config:', err);
      setSaveError(getErrorMessage(err, 'Failed to save configuration'));
    } finally {
      setIsSaving(false);
    }
  };

  const handleSaveAndRun = async () => {
    if (!config) return;
    setIsSaving(true);
    setSaveError(null);
    try {
      if (isNew) {
        const hasSelectedImport =
          Boolean(importSourceId) &&
          (importCharacters || importWriters || importCuration || importRbac);
        const importOptions: ImportOptions | undefined = hasSelectedImport
          ? {
              source_backup_id: importSourceId,
              import_characters: importCuration ? true : importCharacters,
              import_writers: importWriters,
              import_curation: importCuration,
              import_rbac: importRbac,
            }
          : undefined;
        const created = await api.createNewBackup(config, importOptions);
        if (onStart) onStart(created?.backup_id);
        return;
      }
      await api.syncBackup(backupId, { mode: 'incremental', config });
      if (onStart) onStart();
    } catch (err: unknown) {
      console.error('Failed to start backup:', err);
      setSaveError(getErrorMessage(err, 'Failed to start backup'));
      setIsSaving(false);
    }
  };

  const handleSaveAndReindex = async () => {
    if (!config || isNew) return;
    setIsSaving(true);
    setSaveError(null);
    try {
      await api.updateBackupConfig(backupId, config);
      await api.reindexBackup(backupId, { rescan_json: false });
      if (onStart) onStart();
    } catch (err: unknown) {
      console.error('Failed to save config and start offline re-index:', err);
      setSaveError(getErrorMessage(err, 'Failed to save configuration and re-index'));
      setIsSaving(false);
    }
  };

  const isKeepMode = admin.keepMode || false;
  const categoriesList = isKeepMode ? admin.categoriesToKeep || [] : admin.categoriesToIgnore || [];
  const chatroomCategoriesList = admin.chatroomCategories || [];
  const eventCategoriesList = admin.eventCategories || [];

  const addCategory = (value: string) => {
    const val = value.trim();
    if (val && !categoriesList.includes(val)) {
      const list = [...categoriesList, val];
      setConfig({
        ...config,
        admin: { ...admin, [isKeepMode ? 'categoriesToKeep' : 'categoriesToIgnore']: list },
      });
    }
  };

  const removeCategory = (cat: string) => {
    const list = categoriesList.filter((c: string) => c !== cat);
    setConfig({
      ...config,
      admin: { ...admin, [isKeepMode ? 'categoriesToKeep' : 'categoriesToIgnore']: list },
    });
  };

  const addChatroomCategory = (value: string) => {
    const val = value.trim();
    if (!val) return;
    if (isCategoryRefInList(val, eventCategoriesList, knownCategories)) {
      setSaveError('A category cannot belong to both Chatroom Categories and Event Categories.');
      return;
    }
    setSaveError(null);
    if (!isCategoryRefInList(val, chatroomCategoriesList, knownCategories)) {
      const newChatList = [...chatroomCategoriesList, val];
      if (isOffline) {
        setConfig({
          ...config,
          admin: {
            ...admin,
            chatroomCategories: newChatList,
          },
        });
        return;
      }
      const newIgnore = (admin.categoriesToIgnore || []).filter((c: string) => c !== val);
      const newKeep =
        isKeepMode && !(admin.categoriesToKeep || []).includes(val)
          ? [...(admin.categoriesToKeep || []), val]
          : admin.categoriesToKeep || [];
      setConfig({
        ...config,
        admin: {
          ...admin,
          chatroomCategories: newChatList,
          categoriesToIgnore: newIgnore,
          categoriesToKeep: newKeep,
        },
      });
    }
  };

  const removeChatroomCategory = (cat: string) => {
    setConfig({
      ...config,
      admin: { ...admin, chatroomCategories: chatroomCategoriesList.filter((c: string) => c !== cat) },
    });
  };

  const addEventCategory = (value: string) => {
    const val = value.trim();
    if (!val) return;
    if (isCategoryRefInList(val, chatroomCategoriesList, knownCategories)) {
      setSaveError('A category cannot belong to both Chatroom Categories and Event Categories.');
      return;
    }
    setSaveError(null);
    if (!isCategoryRefInList(val, eventCategoriesList, knownCategories)) {
      const newEventList = [...eventCategoriesList, val];
      if (isOffline) {
        setConfig({
          ...config,
          admin: {
            ...admin,
            eventCategories: newEventList,
          },
        });
        return;
      }
      const newIgnore = (admin.categoriesToIgnore || []).filter((c: string) => c !== val);
      const baseKeep = admin.categoriesToKeep || [];
      const nextKeep = isKeepMode
        ? Array.from(new Set([...baseKeep, val]))
        : baseKeep;
      setConfig({
        ...config,
        admin: {
          ...admin,
          eventCategories: newEventList,
          categoriesToIgnore: newIgnore,
          categoriesToKeep: nextKeep,
        },
      });
    }
  };

  const removeEventCategory = (cat: string) => {
    setConfig({
      ...config,
      admin: { ...admin, eventCategories: eventCategoriesList.filter((c: string) => c !== cat) },
    });
  };

  const toggleKeepMode = (keep: boolean) => {
    setConfig({ ...config, admin: { ...admin, keepMode: keep } });
  };

  const updateVerbosity = (key: string, val: boolean) => {
    setConfig({
      ...config,
      admin: { ...admin, verbosity: { ...(admin.verbosity || {}), [key]: val } },
    });
  };

  const inputStyle: React.CSSProperties = {
    width: '100%',
    padding: '0.5rem 0.75rem',
    background: 'var(--bg-tertiary)',
    border: '1px solid var(--border-color)',
    color: 'var(--text-primary)',
    borderRadius: 'var(--radius-sm)',
    fontSize: '0.875rem',
  };

  const canArchive =
    !isNew &&
    !isOffline &&
    (roleLevel === undefined || roleLevel >= ROLE_LEVELS.server_admin);
  const isSyncLocked = syncStatus === 'syncing' || syncStatus === 'paused';

  const formFields = (
    <>
      <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(260px, 1fr))', gap: '1rem' }}>
        <div>
          <label style={{ display: 'block', marginBottom: '0.25rem', color: 'var(--text-secondary)', fontSize: '0.9rem' }}>Backup Name</label>
          <input
            type="text"
            value={admin.backupName || ''}
            onChange={e => setConfig({ ...config, admin: { ...admin, backupName: e.target.value } })}
            style={inputStyle}
          />
        </div>

        <div>
          <label style={{ display: 'block', marginBottom: '0.25rem', color: 'var(--text-secondary)', fontSize: '0.9rem' }}>Server ID</label>
          <input type="text" disabled value={admin.serverId || ''} style={{ ...inputStyle, color: 'var(--text-muted)' }} />
        </div>
      </div>

      <div>
        <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: '0.25rem' }}>
          <label style={{ color: 'var(--text-secondary)', fontSize: '0.9rem' }}>Output Path</label>
          <label style={{ fontSize: '0.8rem', color: 'var(--text-secondary)', cursor: 'pointer', display: 'flex', alignItems: 'center', gap: '0.25rem' }}>
            <input type="checkbox" checked={matchBackupName} onChange={e => setMatchBackupName(e.target.checked)} />
            Match backup name
          </label>
        </div>
        <input
          type="text"
          disabled={matchBackupName}
          value={currentPath}
          onChange={e => setConfig({ ...config, admin: { ...admin, path: e.target.value } })}
          style={{
            ...inputStyle,
            border: `1px solid ${pathConflict ? 'var(--danger)' : 'var(--border-color)'}`,
            color: matchBackupName ? 'var(--text-muted)' : 'var(--text-primary)',
          }}
        />
        {pathConflict && (
          <span style={{ color: 'var(--danger)', fontSize: '0.8rem', marginTop: '0.25rem', display: 'block' }}>
            Warning: A backup at this path already exists.
          </span>
        )}
      </div>

      {!isNew ? (
        <BackupStorageModeModalSection
          currentMode={currentStorageMode}
          canArchive={canArchive}
          isSyncLocked={isSyncLocked}
          onOpenArchiveModal={() => setShowArchiveModal(true)}
        />
      ) : (
        <div className="flex-col gap-xs">
          <label style={{ display: 'block', color: 'var(--text-secondary)', fontSize: '0.9rem' }}>
            Storage Mode
          </label>
          <div style={{ display: 'flex', gap: '1rem', flexWrap: 'wrap' }}>
            <label style={{ cursor: 'pointer', display: 'flex', alignItems: 'center', gap: '0.4rem', fontSize: '0.875rem' }}>
              <input
                type="radio"
                name={`storageMode_${backupId}`}
                checked={currentStorageMode === 'backupless'}
                onChange={() =>
                  setConfig({
                    ...config,
                    admin: { ...admin, storageMode: 'backupless' },
                  })
                }
              />
              <span>
                <strong>Backupless</strong> <span className="text-muted">(lightweight SQLite skeletons, on-demand message hydration)</span>
              </span>
            </label>
            <label style={{ cursor: 'pointer', display: 'flex', alignItems: 'center', gap: '0.4rem', fontSize: '0.875rem' }}>
              <input
                type="radio"
                name={`storageMode_${backupId}`}
                checked={currentStorageMode === 'full'}
                onChange={() =>
                  setConfig({
                    ...config,
                    admin: { ...admin, storageMode: 'full' },
                  })
                }
              />
              <span>
                <strong>Full Backup</strong> <span className="text-muted">(also stores full DCE-compatible Data/*.json files)</span>
              </span>
            </label>
          </div>
          <span className="text-muted" style={{ fontSize: '0.78rem' }}>
            Storage mode (Backupless vs. Full Backup) is permanent once created (only one-way Archive Backup to Offline mode is supported later).
          </span>
        </div>
      )}

      {isNew && sameServerBackups.length > 0 && (
        <div
          className="flex-col gap-sm"
          style={{
            padding: '0.9rem 1rem',
            background: 'var(--bg-tertiary)',
            border: '1px solid var(--border-color)',
            borderRadius: 'var(--radius-sm)',
          }}
        >
          <div className="flex-col gap-xs">
            <label
              htmlFor="new-backup-import-source"
              style={{ color: 'var(--text-secondary)', fontSize: '0.9rem', fontWeight: 600 }}
            >
              Import from existing backup
            </label>
            <select
              id="new-backup-import-source"
              value={importSourceId}
              onChange={e => setImportSourceId(e.target.value)}
              style={inputStyle}
            >
              <option value="">-- Do not import (start fresh) --</option>
              {sameServerBackups.map(b => {
                const bid = String(b.backup_id || b.id || '');
                const label = b.backup_name || b.name || b.server_name || bid;
                return (
                  <option key={bid} value={bid}>
                    {label} (ID: {bid})
                  </option>
                );
              })}
            </select>
          </div>

          {importSourceId && (
            <>
              <div className="flex-col gap-xs" style={{ marginTop: '0.25rem' }}>
                <label
                  style={{
                    display: 'flex',
                    alignItems: 'center',
                    gap: '0.5rem',
                    cursor: importCuration ? 'not-allowed' : 'pointer',
                    fontSize: '0.875rem',
                    opacity: importCuration ? 0.85 : 1,
                  }}
                >
                  <input
                    type="checkbox"
                    checked={importCuration ? true : importCharacters}
                    disabled={importCuration}
                    onChange={e => setImportCharacters(e.target.checked)}
                  />
                  <span>
                    <strong>Characters &amp; Groups</strong>{' '}
                    {importCuration && (
                      <span className="text-muted">(required &amp; locked when importing Curation)</span>
                    )}
                  </span>
                </label>

                <label
                  style={{
                    display: 'flex',
                    alignItems: 'center',
                    gap: '0.5rem',
                    cursor: 'pointer',
                    fontSize: '0.875rem',
                  }}
                >
                  <input
                    type="checkbox"
                    checked={importWriters}
                    onChange={e => setImportWriters(e.target.checked)}
                  />
                  <span>
                    <strong>Writers</strong>
                  </span>
                </label>

                <label
                  style={{
                    display: 'flex',
                    alignItems: 'center',
                    gap: '0.5rem',
                    cursor: 'pointer',
                    fontSize: '0.875rem',
                  }}
                >
                  <input
                    type="checkbox"
                    checked={importCuration}
                    onChange={e => {
                      const checked = e.target.checked;
                      setImportCuration(checked);
                      if (checked) {
                        setImportCharacters(true);
                      }
                    }}
                  />
                  <span>
                    <strong>Curation</strong>{' '}
                    <span className="text-muted">
                      (resolved/manual issues, flagged messages, custom scene/event names)
                    </span>
                  </span>
                </label>

                <label
                  style={{
                    display: 'flex',
                    alignItems: 'center',
                    gap: '0.5rem',
                    cursor: 'pointer',
                    fontSize: '0.875rem',
                  }}
                >
                  <input
                    type="checkbox"
                    checked={importRbac}
                    onChange={e => setImportRbac(e.target.checked)}
                  />
                  <span>
                    <strong>RBAC rules</strong>
                  </span>
                </label>
              </div>

              {!importCharacters && !importWriters && !importCuration && !importRbac && (
                <div className="text-muted" style={{ fontSize: '0.8rem' }}>
                  Select at least one dataset above to import from the chosen backup.
                </div>
              )}

              <div
                className="banner-info mb-0 flex-row items-start gap-xs"
                style={{ padding: '0.65rem 0.85rem', fontSize: '0.8rem', lineHeight: 1.45 }}
              >
                <Info size={15} style={{ flexShrink: 0, marginTop: '2px' }} />
                <div>
                  <strong>Fresh Sync &amp; Reconciliation:</strong> Channel records and{' '}
                  <code>skeletons.sqlite</code> are <strong>NOT</strong> cloned from the source backup.
                  A fresh Discord sync will run using your selected categories above and reconcile
                  imported curation against synced messages; items in excluded or deleted channels (or
                  incompatible category roles) are automatically skipped.
                </div>
              </div>
            </>
          )}
        </div>
      )}

      <BackupCategorySelector
        backupId={backupId}
        isOffline={isOffline}
        isKeepMode={isKeepMode}
        toggleKeepMode={toggleKeepMode}
        categoriesList={categoriesList}
        addCategory={addCategory}
        removeCategory={removeCategory}
        chatroomCategoriesList={chatroomCategoriesList}
        addChatroomCategory={addChatroomCategory}
        removeChatroomCategory={removeChatroomCategory}
        eventCategoriesList={eventCategoriesList}
        addEventCategory={addEventCategory}
        removeEventCategory={removeEventCategory}
        serverCategories={serverCategories}
        backupCategories={backupCategories}
        loadingCategories={loadingCategories}
        categoriesError={categoriesError}
      />

      <div>
        <button
          type="button"
          onClick={() => setShowExtra(!showExtra)}
          style={{ background: 'transparent', border: 'none', color: 'var(--accent-secondary)', display: 'flex', alignItems: 'center', gap: '0.25rem', padding: 0, cursor: 'pointer', fontSize: '0.9rem' }}
        >
          {showExtra ? <ChevronDown size={16} /> : <ChevronRight size={16} />}
          Advanced settings
        </button>

        {showExtra && (
          <div style={{ padding: '1rem', background: 'var(--bg-tertiary)', borderRadius: '8px', border: '1px solid var(--border-color)', marginTop: '0.5rem' }}>
            <div style={{ display: 'flex', gap: '2rem', flexWrap: 'wrap' }}>
              <div>
                <strong style={{ display: 'block', marginBottom: '0.5rem', color: 'var(--text-secondary)', fontSize: '0.85rem' }}>Verbosity levels</strong>
                <div style={{ display: 'flex', flexDirection: 'column', gap: '0.25rem', fontSize: '0.85rem' }}>
                  {['info', 'debug', 'console', 'log'].map(key => (
                    <label key={key} style={{ display: 'flex', alignItems: 'center', gap: '0.5rem', cursor: 'pointer' }}>
                      <input type="checkbox" checked={admin.verbosity?.[key] || false} onChange={e => updateVerbosity(key, e.target.checked)} />
                      Show {key} messages
                    </label>
                  ))}
                </div>
              </div>
              <div>
                <strong style={{ display: 'block', marginBottom: '0.5rem', color: 'var(--text-secondary)', fontSize: '0.85rem' }}>Other settings</strong>
                <div style={{ display: 'flex', flexDirection: 'column', gap: '0.25rem', fontSize: '0.85rem' }}>
                  <label style={{ display: 'flex', alignItems: 'center', gap: '0.5rem', cursor: 'pointer' }}>
                    <input type="checkbox" checked={admin.verbosity?.debugFiles || false} onChange={e => updateVerbosity('debugFiles', e.target.checked)} />
                    Keep debug files
                  </label>
                </div>
              </div>
            </div>
          </div>
        )}
      </div>
    </>
  );

  if (isModal) {
    if (showArchiveModal && (currentStorageMode === 'full' || currentStorageMode === 'backupless')) {
      return (
        <ArchiveBackupModal
          backupId={backupId}
          backupName={(admin.backupName as string) || (admin.serverName as string) || backupId}
          currentMode={currentStorageMode}
          onClose={() => setShowArchiveModal(false)}
          onArchived={res => {
            setShowArchiveModal(false);
            if (res.status === 'started') {
              onStart?.();
            } else if (onArchived) {
              onArchived(res);
            } else {
              onCancel();
            }
          }}
        />
      );
    }

    return (
      <BackupFormModal
        backupId={backupId}
        admin={admin}
        isSaving={isSaving}
        saveError={saveError}
        isOffline={isOffline}
        onCancel={onCancel}
        handleSaveOnly={handleSaveOnly}
        handleSaveAndRun={handleSaveAndRun}
        handleSaveAndReindex={handleSaveAndReindex}
      >
        {formFields}
      </BackupFormModal>
    );
  }

  return (
    <div style={{ background: 'var(--bg-secondary)', padding: '1.5rem', borderRadius: '8px', border: '1px solid var(--border-color)' }}>
      <h3 style={{ margin: '0 0 1rem 0' }}>
        Configure Backup: {admin.serverName} <span style={{ fontSize: '0.75em', color: 'var(--text-secondary)', fontWeight: 'normal' }}>({admin.serverId})</span>
      </h3>

      <div style={{ display: 'flex', flexDirection: 'column', gap: '1.5rem' }}>
        {saveError && (
          <div className="banner-danger">
            {saveError}
          </div>
        )}
        {formFields}

        <div className="flex-row gap-sm items-center mt-md">
          <button
            type="button"
            onClick={handleSaveAndRun}
            disabled={isSaving}
            className="btn btn-primary"
          >
            {isSaving && <Loader2 size={16} className="animate-spin" />}
            Start backup
          </button>
          <button
            type="button"
            onClick={onCancel}
            disabled={isSaving}
            className="btn btn-secondary"
          >
            Cancel
          </button>
        </div>
      </div>
    </div>
  );
};
