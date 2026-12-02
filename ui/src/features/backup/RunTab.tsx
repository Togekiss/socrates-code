import { useEffect, useState, useCallback, useRef } from 'react';
import { api, getErrorMessage } from '@/api';
import {
  AlertTriangle,
  Archive,
  CheckCircle,
  Clock,
  Database,
  FileJson,
  HardDrive,
  Info,
  Lock,
  PauseCircle,
  Play,
  RefreshCw,
  RotateCw,
  Sliders,
  StopCircle,
  Trash2,
  Users,
  X,
  XCircle,
} from 'lucide-react';
import { BackupForm } from '@/features/backup/BackupForm';
import { PanelSurface, Button, Badge, LogConsole, Modal } from '@/components/ui';
import type { BackupConfig, BackupInfo, GlobalConfig, User } from '@/types';
import { getRoleLevel, ROLE_LEVELS } from '@/utils/rbac';
import { calcCompletionPct } from '@/utils/formatters';

type MaintenanceActionType =
  | 'prune_characters'
  | 'clear_manual_issues'
  | 'clear_manual_flagged';

interface RunTabProps {
  backupId: string;
  backupInfo?: BackupInfo | null;
  user?: User | null;
  roleLevel?: number;
  statusPollTick?: number;
  onPollStatus?: () => void;
  onRefreshSummary?: () => void;
  onBackupInfoChange?: (info: BackupInfo) => void;
}

export const RunTab = ({
  backupId,
  backupInfo: propBackupInfo,
  user,
  roleLevel: propRoleLevel,
  statusPollTick = 0,
  onPollStatus,
  onRefreshSummary,
  onBackupInfoChange,
}: RunTabProps) => {
  const [globalConfig, setGlobalConfig] = useState<GlobalConfig | null>(null);
  const [localBackupInfo, setLocalBackupInfo] = useState<BackupInfo | null>(null);
  const [backupConfig, setBackupConfig] = useState<BackupConfig | null>(null);
  const [isFormOpen, setIsFormOpen] = useState<boolean>(false);
  const [showConfigLockedModal, setShowConfigLockedModal] = useState(false);
  const [showRescanConfirmModal, setShowRescanConfirmModal] = useState(false);
  const [pendingMaintenanceAction, setPendingMaintenanceAction] =
    useState<MaintenanceActionType | null>(null);
  const [maintenanceBusy, setMaintenanceBusy] = useState(false);
  const [maintenanceBanner, setMaintenanceBanner] = useState<{
    variant: 'success' | 'danger';
    message: string;
  } | null>(null);
  const [backupLogs, setBackupLogs] = useState<string[]>([]);
  const [loadingLogs, setLoadingLogs] = useState(false);
  const [isUpgrading, setIsUpgrading] = useState(false);
  const [activeAction, setActiveAction] = useState<
    'sync' | 'resume' | 'rescan_discord' | 'rescan_local_json' | 'reindex' | null
  >(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const wasRunningRef = useRef(false);
  const activeBackupIdRef = useRef(backupId);
  const logsInFlightRef = useRef(false);

  const backupInfo = propBackupInfo !== undefined ? propBackupInfo : localBackupInfo;
  const effectiveRoleLevel = propRoleLevel ?? backupInfo?.role_level ?? getRoleLevel(backupInfo?.effective_role);
  const canManageBackup = effectiveRoleLevel >= ROLE_LEVELS.server_admin;
  const isInstanceAdmin = user?.is_instance_admin === true;

  useEffect(() => {
    activeBackupIdRef.current = backupId;
    wasRunningRef.current = false;
    setLocalBackupInfo(null);
    setBackupLogs([]);
    setIsFormOpen(false);
    setShowConfigLockedModal(false);
    setShowRescanConfirmModal(false);
    setPendingMaintenanceAction(null);
    setMaintenanceBusy(false);
    setMaintenanceBanner(null);
    setActiveAction(null);
    setActionError(null);
  }, [backupId]);

  const fetchConfig = useCallback(() => {
    api.getGlobalConfig().then(setGlobalConfig).catch(console.error);
  }, []);

  const fetchBackupConfig = useCallback(() => {
    if (!backupId) return;
    const requestedId = backupId;
    api
      .getBackupConfig(requestedId)
      .then(res => {
        if (activeBackupIdRef.current === requestedId) {
          setBackupConfig(res);
        }
      })
      .catch(() => {
        // Keep existing config on transient errors
      });
  }, [backupId]);

  const fetchBackupInfoStandalone = useCallback(() => {
    if (!backupId || propBackupInfo !== undefined) return;
    const requestedId = backupId;
    api
      .getBackupInfo(requestedId)
      .then(res => {
        if (activeBackupIdRef.current !== requestedId) return;
        setLocalBackupInfo(res);
        onBackupInfoChange?.(res);
      })
      .catch(() => {
        // Preserve previous backupInfo on transient errors
      });
  }, [backupId, propBackupInfo, onBackupInfoChange]);

  const fetchLogs = useCallback(
    (showLoading: boolean = true) => {
      if (!backupId || logsInFlightRef.current) return;
      const requestedId = backupId;
      logsInFlightRef.current = true;
      if (showLoading) setLoadingLogs(true);
      api
        .getBackupLogs(requestedId, 50)
        .then(res => {
          if (activeBackupIdRef.current === requestedId) {
            setBackupLogs(res.lines || []);
          }
        })
        .catch(console.error)
        .finally(() => {
          logsInFlightRef.current = false;
          if (showLoading) setLoadingLogs(false);
        });
    },
    [backupId]
  );

  const clearLogs = () => {
    if (!backupId) return;
    api.clearBackupLogs(backupId).then(() => setBackupLogs([])).catch(console.error);
  };

  const downloadLogs = async () => {
    if (!backupId) return;
    try {
      const text = await api.getBackupRawLogs(backupId);
      const blob = new Blob([text], { type: 'text/plain;charset=utf-8' });
      const url = URL.createObjectURL(blob);
      const link = document.createElement('a');
      link.href = url;
      link.download = `backup-${backupId}-execution.log`;
      link.click();
      URL.revokeObjectURL(url);
    } catch (err) {
      console.error('Failed to download raw backup logs:', err);
    }
  };

  useEffect(() => {
    if (isInstanceAdmin) {
      fetchConfig();
    } else {
      setGlobalConfig(null);
    }
  }, [isInstanceAdmin, fetchConfig]);

  useEffect(() => {
    fetchBackupConfig();
    fetchBackupInfoStandalone();
    fetchLogs(true);
  }, [fetchBackupConfig, fetchBackupInfoStandalone, fetchLogs]);

  const syncStatus = backupInfo?.sync_status ?? (backupInfo?.status === 'running' ? 'syncing' : backupInfo?.status === 'failed' ? 'failed' : 'idle');
  const isSyncing =
    syncStatus === 'syncing' ||
    backupInfo?.status === 'running' ||
    Boolean(backupInfo?.steps && Object.values(backupInfo.steps).some(s => s === 'running'));
  const isAnyRunning = isUpgrading || isSyncing;

  useEffect(() => {
    if (isAnyRunning) {
      wasRunningRef.current = true;
      if (statusPollTick > 0) {
        fetchLogs(false);
      }
      return;
    }

    if (wasRunningRef.current) {
      wasRunningRef.current = false;
      setActiveAction(null);
      fetchLogs(false);
    }
  }, [isAnyRunning, statusPollTick, fetchLogs]);

  const refreshStatus = useCallback(() => {
    if (onPollStatus) {
      onPollStatus();
    } else {
      fetchBackupInfoStandalone();
    }
  }, [onPollStatus, fetchBackupInfoStandalone]);

  const markOptimisticSyncing = useCallback(() => {
    wasRunningRef.current = true;
    if (!backupInfo) return;
    const newInfo: BackupInfo = {
      ...backupInfo,
      status: 'running',
      sync_status: 'syncing',
      sync_error: null,
    };
    if (propBackupInfo === undefined) {
      setLocalBackupInfo(newInfo);
    }
    if (onBackupInfoChange) {
      onBackupInfoChange(newInfo);
    }
  }, [backupInfo, propBackupInfo, onBackupInfoChange]);

  const handleSyncMode = (mode: 'incremental' | 'resume' | 'rescan_discord' | 'rescan_local_json') => {
    if (!backupId || isAnyRunning) return;
    setActionError(null);
    setActiveAction(
      mode === 'incremental'
        ? 'sync'
        : mode === 'resume'
        ? 'resume'
        : mode
    );
    markOptimisticSyncing();

    api
      .syncBackup(backupId, { mode })
      .then(() => {
        fetchLogs(false);
        setTimeout(refreshStatus, 1000);
      })
      .catch(err => {
        console.error(`Failed to start sync (${mode}):`, err);
        setActionError(getErrorMessage(err, `Failed to start sync (${mode}).`));
        wasRunningRef.current = false;
        setActiveAction(null);
        refreshStatus();
        fetchLogs(false);
      });
  };

  const runOfflineReindex = (rescanJson: boolean) => {
    if (!backupId || isAnyRunning) return;
    setActionError(null);
    setActiveAction(rescanJson ? 'rescan_local_json' : 'reindex');
    markOptimisticSyncing();

    api
      .reindexBackup(backupId, { rescan_json: rescanJson })
      .then(() => {
        fetchLogs(false);
        setTimeout(refreshStatus, 1000);
      })
      .catch(err => {
        const label = rescanJson ? 'local JSON rescan' : 'offline re-index';
        console.error(`Failed to start ${label}:`, err);
        setActionError(getErrorMessage(err, `Failed to start ${label}.`));
        wasRunningRef.current = false;
        setActiveAction(null);
        refreshStatus();
        fetchLogs(false);
      });
  };

  const handleOfflineReindex = () => runOfflineReindex(false);

  const handleUpgradeDatabase = async () => {
    if (!backupId || isUpgrading || isAnyRunning) return;
    setActionError(null);
    setIsUpgrading(true);
    try {
      await api.upgradeBackup(backupId);
      refreshStatus();
      if (onRefreshSummary) {
        onRefreshSummary();
      }
      fetchLogs(false);
    } catch (err) {
      console.error('Failed to upgrade database:', err);
      setActionError(getErrorMessage(err, 'Failed to upgrade database.'));
      refreshStatus();
    } finally {
      setIsUpgrading(false);
    }
  };

  const cancelRun = () => {
    setActionError(null);
    api
      .cancelRun(backupId)
      .then(() => {
        wasRunningRef.current = false;
        setActiveAction(null);
        refreshStatus();
        if (onRefreshSummary) {
          onRefreshSummary();
        }
        fetchLogs(false);
      })
      .catch(err => {
        console.error('Failed to cancel run:', err);
        setActionError(getErrorMessage(err, 'Failed to cancel sync.'));
        refreshStatus();
      });
  };

  const handleConfirmMaintenance = async () => {
    if (!backupId || !pendingMaintenanceAction || maintenanceBusy) return;
    setMaintenanceBusy(true);
    setMaintenanceBanner(null);
    try {
      if (pendingMaintenanceAction === 'prune_characters') {
        const res = await api.pruneUnusedCharacters(backupId);
        const prunedGroups = res.pruned_groups ?? 0;
        setMaintenanceBanner({
          variant: 'success',
          message: `Pruned ${res.pruned_characters} unused character(s) and ${prunedGroups} empty group(s), unnested ${res.unnested_children} child character(s), and preserved ${res.preserved_characters} referenced character(s).`,
        });
      } else if (pendingMaintenanceAction === 'clear_manual_issues') {
        const res = await api.clearUnresolvedManualIssues(backupId);
        setMaintenanceBanner({
          variant: 'success',
          message: `Deleted ${res.deleted} unresolved manual scene issue(s).`,
        });
      } else {
        const res = await api.clearUnresolvedManualFlagged(backupId);
        setMaintenanceBanner({
          variant: 'success',
          message: `Deleted ${res.deleted} unresolved manual flagged message(s).`,
        });
      }
      setPendingMaintenanceAction(null);
      refreshStatus();
      onRefreshSummary?.();
      fetchLogs(false);
    } catch (err) {
      console.error(`Maintenance action (${pendingMaintenanceAction}) failed:`, err);
      setMaintenanceBanner({
        variant: 'danger',
        message: getErrorMessage(err, 'Maintenance action failed.'),
      });
      setPendingMaintenanceAction(null);
    } finally {
      setMaintenanceBusy(false);
    }
  };

  if (!backupInfo) {
    return (
      <div className="empty-state">
        <p className="empty-state-desc">Select a Codex to view sync &amp; pipeline controls.</p>
      </div>
    );
  }

  const title = backupInfo.name || backupInfo.server_name || backupId;
  const storageMode = backupInfo.storage_mode || 'backupless';
  const isOffline = storageMode === 'offline';
  const activeSyncMode = backupInfo.active_sync_mode ?? null;
  const isConfigLocked = isSyncing || syncStatus === 'paused';
  const maintenanceLocked = isAnyRunning || syncStatus === 'paused' || maintenanceBusy;
  const channelsTotal = backupInfo.channels_total ?? 0;
  const channelsDone = backupInfo.channels_done ?? 0;
  const progressPct = calcCompletionPct(channelsDone, channelsTotal);
  const canResume =
    !isOffline &&
    (syncStatus === 'paused' ||
      (syncStatus === 'failed' && channelsTotal > 0 && channelsDone < channelsTotal));

  const resumeButtonLabel =
    activeSyncMode === 'archive'
      ? 'Resume Archive'
      : activeSyncMode === 'refresh_discord'
      ? 'Resume Refresh'
      : 'Resume Sync';

  const runningButtonLabel =
    activeAction === 'reindex'
      ? 'Re-indexing...'
      : activeAction === 'rescan_local_json'
      ? 'Rescanning JSONs...'
      : activeAction === 'rescan_discord' || activeSyncMode === 'refresh_discord'
      ? 'Refreshing...'
      : activeSyncMode === 'archive'
      ? 'Archiving...'
      : 'Syncing...';

  const renderSyncBadge = () => {
    if (isSyncing) {
      const syncingLabel =
        activeSyncMode === 'archive'
          ? 'ARCHIVING'
          : activeSyncMode === 'refresh_discord'
          ? 'REFRESHING HISTORY'
          : 'SYNCING';
      return (
        <Badge variant="accent">
          <Clock size={14} className="animate-spin" />
          <span>{syncingLabel}</span>
        </Badge>
      );
    }
    if (syncStatus === 'paused') {
      const pausedLabel =
        activeSyncMode === 'archive'
          ? 'PAUSED (ARCHIVE)'
          : activeSyncMode === 'refresh_discord'
          ? 'PAUSED (REFRESH)'
          : 'PAUSED';
      return (
        <Badge variant="warning">
          <PauseCircle size={14} />
          <span>{pausedLabel}</span>
        </Badge>
      );
    }
    if (syncStatus === 'failed') {
      return (
        <Badge variant="danger">
          <XCircle size={14} />
          <span>FAILED</span>
        </Badge>
      );
    }
    if (backupInfo.last_synced_at || backupInfo.status === 'success') {
      return (
        <Badge variant="success">
          <CheckCircle size={14} />
          <span>{isOffline ? 'IDLE (OFFLINE)' : 'IDLE (SYNCED)'}</span>
        </Badge>
      );
    }
    return (
      <Badge variant="neutral">
        <AlertTriangle size={14} />
        <span>NOT SYNCED</span>
      </Badge>
    );
  };

  const renderStorageModeBadge = () => {
    if (storageMode === 'offline') {
      return (
        <Badge variant="neutral">
          <Archive size={13} />
          <span>Offline / Archived</span>
        </Badge>
      );
    }
    if (storageMode === 'full') {
      return (
        <Badge variant="info">
          <HardDrive size={13} />
          <span>Full</span>
        </Badge>
      );
    }
    return (
      <Badge variant="accent">
        <Database size={13} />
        <span>Backupless</span>
      </Badge>
    );
  };

  const maintenanceModalConfig = (() => {
    if (pendingMaintenanceAction === 'prune_characters') {
      return {
        title: 'Confirm Prune Unused Characters',
        confirmLabel: 'Prune Unused Characters',
        body:
          'Scans skeletons.sqlite, manual message overrides, and scene participants to identify characters with zero remaining references. Any surviving child characters (alter egos, familiars, or NPCs) whose parent is unused will be safely unnested before deleting unused rows.',
      };
    }
    if (pendingMaintenanceAction === 'clear_manual_issues') {
      return {
        title: 'Confirm Delete All Unresolved Manual Scene Issues',
        confirmLabel: 'Delete Unresolved Manual Issues',
        body:
          'Permanently deletes all unresolved manual scene issues in this Codex. Auto-detected scene issues and already-resolved issues will NOT be deleted.',
      };
    }
    if (pendingMaintenanceAction === 'clear_manual_flagged') {
      return {
        title: 'Confirm Delete All Unresolved Manual Flagged Messages',
        confirmLabel: 'Delete Unresolved Manual Flagged',
        body:
          'Permanently deletes all unresolved manual flagged messages in this Codex. Auto-detected flagged messages and already-resolved items will NOT be deleted.',
      };
    }
    return null;
  })();

  return (
    <div className="flex-col gap-xl">
      <PanelSurface className="flex-col gap-lg">
        {/* Header */}
        <div className="flex-row items-center justify-between flex-wrap gap-lg">
          <div>
            <h2 style={{ margin: 0, fontSize: '1.35rem', color: 'var(--text-primary)' }}>{title}</h2>
            <div className="flex-row items-center gap-xs flex-wrap" style={{ marginTop: '0.35rem' }}>
              {renderSyncBadge()}
              {renderStorageModeBadge()}
              {backupInfo.is_schema_outdated && (
                <Badge variant="danger">
                  Schema v{backupInfo.schema_version ?? '?'} (Outdated)
                </Badge>
              )}
            </div>
          </div>

          {canManageBackup && (
            <Button
              variant="secondary"
              size="sm"
              onClick={() => {
                if (isConfigLocked) {
                  setShowConfigLockedModal(true);
                } else {
                  setIsFormOpen(true);
                }
              }}
              icon={<Sliders size={15} />}
              title={
                isConfigLocked
                  ? 'Finish or cancel the current sync before editing configuration.'
                  : 'Edit Codex configuration'
              }
            >
              Edit Configuration
            </Button>
          )}
        </div>

        {/* Offline / Archived Mode Info Banner */}
        {isOffline && (
          <div className="banner-info mb-0" style={{ padding: '0.7rem 0.95rem' }}>
            <div className="flex-row items-center gap-xs">
              <Info size={16} style={{ flexShrink: 0 }} />
              <span className="text-sm">
                <strong>Offline / Archived Mode:</strong> Discord syncing is disabled. You can still
                update category roles and run <strong>Offline Re-index</strong>
                {backupInfo.has_data_files ? ' or Rescan Local JSONs' : ''}.
              </span>
            </div>
          </div>
        )}

        {/* Pending Category Role Changes Banner */}
        {backupInfo.has_pending_role_changes && (
          <div className="banner-warning mb-0" role="status" style={{ padding: '0.75rem 1rem' }}>
            <div className="flex-row items-center gap-xs" style={{ flex: '1 1 320px' }}>
              <AlertTriangle size={18} style={{ flexShrink: 0 }} />
              <span className="text-sm">
                <strong>Pending Category Role Changes:</strong> One or more channels have an indexed
                role that differs from your current Chatroom / Event configuration. Run{' '}
                <strong>Offline Re-index</strong>
                {!isOffline ? ' (or Sync Updates)' : ''} to reclassify affected channels.
              </span>
            </div>
            {canManageBackup && (
              <div className="flex-row items-center gap-xs flex-wrap">
                <Button
                  variant="warning"
                  size="xs"
                  onClick={handleOfflineReindex}
                  disabled={isAnyRunning || syncStatus === 'paused'}
                  icon={<RotateCw size={12} />}
                >
                  Run Offline Re-index
                </Button>
                {!isOffline && !canResume && (
                  <Button
                    variant="secondary"
                    size="xs"
                    onClick={() => handleSyncMode('incremental')}
                    disabled={isAnyRunning}
                    icon={<Play size={12} />}
                  >
                    Sync Updates
                  </Button>
                )}
              </div>
            )}
          </div>
        )}

        {/* Sync Progress & Timestamps */}
        <div
          style={{
            background: 'var(--bg-tertiary)',
            border: '1px solid var(--border-color)',
            borderRadius: '8px',
            padding: '0.9rem 1rem',
            display: 'flex',
            flexDirection: 'column',
            gap: '0.6rem',
          }}
        >
          <div className="flex-row items-center justify-between flex-wrap gap-sm">
            <span className="text-sm font-semibold text-primary">
              Channel Sync Progress:{' '}
              {channelsTotal > 0 ? `${channelsDone} / ${channelsTotal} channels (${progressPct}%)` : 'No channels tracked yet'}
            </span>
            <span className="text-sm text-secondary">
              Last synced:{' '}
              {backupInfo.last_synced_at
                ? new Date(backupInfo.last_synced_at).toLocaleString()
                : 'Never'}
            </span>
          </div>

          <div
            role="progressbar"
            aria-valuenow={progressPct}
            aria-valuemin={0}
            aria-valuemax={100}
            style={{
              width: '100%',
              height: '8px',
              borderRadius: '999px',
              background: 'rgba(255, 255, 255, 0.08)',
              overflow: 'hidden',
            }}
          >
            <div
              style={{
                width: `${progressPct}%`,
                height: '100%',
                background:
                  syncStatus === 'failed'
                    ? 'var(--danger)'
                    : syncStatus === 'paused'
                    ? 'var(--warning)'
                    : 'var(--accent-primary)',
                transition: 'width 0.25s ease',
              }}
            />
          </div>

          {backupInfo.sync_started_at && isSyncing && (
            <div className="text-sm text-muted">
              Started at: {new Date(backupInfo.sync_started_at).toLocaleString()}
            </div>
          )}
        </div>

        {/* Error Notices */}
        {(actionError || (backupInfo.sync_error && (syncStatus === 'failed' || syncStatus === 'paused'))) && (
          <div className="banner-danger">
            <span className="text-md">{actionError || backupInfo.sync_error}</span>
          </div>
        )}

        {/* Action Buttons Toolbar */}
        {canManageBackup && (
          <div className="flex-row items-center gap-sm flex-wrap" style={{ marginTop: '0.25rem' }}>
            {!isOffline && (
              <Button
                variant={canResume ? 'warning' : 'primary'}
                size="sm"
                onClick={() => handleSyncMode(canResume ? 'resume' : 'incremental')}
                disabled={isAnyRunning}
                loading={isSyncing && (activeAction === 'sync' || activeAction === 'resume' || activeAction === null)}
                icon={<Play size={15} />}
              >
                {isSyncing ? runningButtonLabel : canResume ? resumeButtonLabel : 'Sync Updates'}
              </Button>
            )}

            {!isOffline && isSyncing && (
              <Button
                variant="danger"
                size="sm"
                onClick={cancelRun}
                icon={<StopCircle size={15} />}
              >
                Cancel
              </Button>
            )}

            <div
              className="flex-row items-center gap-xs flex-wrap"
              style={
                !isOffline
                  ? {
                      paddingLeft: '0.75rem',
                      borderLeft: '1px solid var(--border-color)',
                    }
                  : undefined
              }
            >
              <span className="form-hint" style={{ marginRight: '0.25rem' }}>Pipeline:</span>

              <Button
                variant="secondary"
                size="xs"
                onClick={handleOfflineReindex}
                disabled={isAnyRunning || syncStatus === 'paused'}
                loading={isSyncing && activeAction === 'reindex'}
                icon={<RotateCw size={12} />}
                title="Recompute Codex indexing (scenes, sessions, and events) offline from skeletons.sqlite"
              >
                Offline Re-index
              </Button>

              {!isOffline && (
                <Button
                  variant="secondary"
                  size="xs"
                  onClick={() => setShowRescanConfirmModal(true)}
                  disabled={isAnyRunning}
                  loading={isSyncing && activeAction === 'rescan_discord'}
                  icon={<RefreshCw size={12} />}
                  title="Archive-safe full history refresh (after=0): catches >24h edits & deletions while preserving deleted history and unselected categories"
                >
                  Full History Refresh
                </Button>
              )}

              {(storageMode === 'full' || storageMode === 'offline') && Boolean(backupInfo.has_data_files) && (
                <Button
                  variant="secondary"
                  size="xs"
                  onClick={() => runOfflineReindex(true)}
                  disabled={isAnyRunning || syncStatus === 'paused'}
                  loading={isSyncing && activeAction === 'rescan_local_json'}
                  icon={<FileJson size={12} />}
                  title="Rebuild Codex skeletons.sqlite bitmasks offline from local raw Discord message backup Data/*.json files"
                >
                  Rescan Local JSONs
                </Button>
              )}

              <Button
                variant={backupInfo.is_schema_outdated ? 'danger' : 'secondary'}
                size="xs"
                onClick={handleUpgradeDatabase}
                disabled={isAnyRunning || syncStatus === 'paused'}
                loading={isUpgrading}
                icon={<Database size={12} />}
              >
                Upgrade Database
              </Button>
            </div>
          </div>
        )}
      </PanelSurface>

      {/* Admin-Only Backup & Curation Maintenance Section */}
      {canManageBackup && (
        <PanelSurface className="flex-col gap-md">
          <div className="flex-row items-center justify-between flex-wrap gap-sm">
            <div>
              <h3 className="m-0 text-primary" style={{ fontSize: '1.05rem' }}>
                Codex &amp; Curation Maintenance
              </h3>
              <p className="text-muted text-sm m-0" style={{ marginTop: '0.2rem' }}>
                Cleanup actions for unreferenced characters and unresolved manual curation entries.
              </p>
            </div>
          </div>

          {maintenanceBanner && (
            <div className={`banner-${maintenanceBanner.variant} mb-0`} role="status">
              <span className="text-sm">{maintenanceBanner.message}</span>
              <button
                type="button"
                className="btn btn-ghost btn-xs"
                onClick={() => setMaintenanceBanner(null)}
                aria-label="Dismiss maintenance message"
              >
                <X size={14} />
              </button>
            </div>
          )}

          <div className="flex-row items-center gap-sm flex-wrap">
            <Button
              variant="secondary"
              size="sm"
              disabled={maintenanceLocked}
              loading={maintenanceBusy && pendingMaintenanceAction === 'prune_characters'}
              onClick={() => setPendingMaintenanceAction('prune_characters')}
              icon={<Users size={14} />}
              title={
                maintenanceLocked
                  ? 'Finish or cancel the current sync before running maintenance.'
                  : 'Remove characters not referenced in skeletons.sqlite or curation tables'
              }
            >
              Prune Unused Characters
            </Button>

            <Button
              variant="danger"
              size="sm"
              disabled={maintenanceLocked}
              loading={maintenanceBusy && pendingMaintenanceAction === 'clear_manual_issues'}
              onClick={() => setPendingMaintenanceAction('clear_manual_issues')}
              icon={<Trash2 size={14} />}
              title={
                maintenanceLocked
                  ? 'Finish or cancel the current sync before running maintenance.'
                  : 'Delete all unresolved manual scene issues (auto-detected & resolved stay intact)'
              }
            >
              Delete All Unresolved Manual Scene Issues
            </Button>

            <Button
              variant="danger"
              size="sm"
              disabled={maintenanceLocked}
              loading={maintenanceBusy && pendingMaintenanceAction === 'clear_manual_flagged'}
              onClick={() => setPendingMaintenanceAction('clear_manual_flagged')}
              icon={<Trash2 size={14} />}
              title={
                maintenanceLocked
                  ? 'Finish or cancel the current sync before running maintenance.'
                  : 'Delete all unresolved manual flagged messages (auto-detected & resolved stay intact)'
              }
            >
              Delete All Unresolved Manual Flagged Messages
            </Button>
          </div>
        </PanelSurface>
      )}

      {/* Execution Log Console */}
      <LogConsole
        logs={backupLogs}
        loading={loadingLogs}
        onRefresh={() => fetchLogs(true)}
        onClear={canManageBackup ? clearLogs : undefined}
        onDownload={downloadLogs}
        downloadFilename={`backup-${backupId}-execution.log`}
        title="Live Execution Console"
        emptyMessage="No execution log entries recorded."
      />

      {/* Config Edit Locked Modal (Syncing or Paused) */}
      <Modal
        isOpen={showConfigLockedModal}
        onClose={() => setShowConfigLockedModal(false)}
        title={
          <div className="flex-row items-center gap-xs">
            <Lock size={18} style={{ color: 'var(--warning)' }} />
            <span>Configuration Locked</span>
          </div>
        }
        size="sm"
        footer={
          <div className="flex-row items-center justify-end w-full">
            <Button variant="primary" size="sm" onClick={() => setShowConfigLockedModal(false)}>
              OK
            </Button>
          </div>
        }
      >
        <p className="text-md text-primary m-0" style={{ lineHeight: 1.5 }}>
          Finish or cancel the current sync before editing configuration.
        </p>
      </Modal>

      {/* Full History Refresh Confirmation Modal */}
      <Modal
        isOpen={showRescanConfirmModal}
        onClose={() => setShowRescanConfirmModal(false)}
        title={
          <div className="flex-row items-center gap-xs">
            <RefreshCw size={18} className="text-accent" />
            <span>Confirm Full History Refresh</span>
          </div>
        }
        size="md"
        footer={
          <div className="flex-row items-center justify-end gap-sm">
            <Button variant="ghost" onClick={() => setShowRescanConfirmModal(false)}>
              Cancel
            </Button>
            <Button
              variant="primary"
              onClick={() => {
                setShowRescanConfirmModal(false);
                handleSyncMode('rescan_discord');
              }}
              icon={<RefreshCw size={14} />}
            >
              Start Full History Refresh
            </Button>
          </div>
        }
      >
        <div className="banner-info mb-0 flex-col items-start gap-sm" role="status">
          <p style={{ margin: 0, fontSize: '0.875rem', lineHeight: 1.5 }}>
            <strong>Full History Refresh</strong> re-scans your selected live Discord channels from
            the beginning (<code>after=0</code>) to catch edits and deletions older than 24 hours.
          </p>
          <p style={{ margin: 0, fontSize: '0.85rem', lineHeight: 1.5 }}>
            This operation is <strong>archive-safe and non-destructive</strong>: previously archived
            deleted messages are preserved with <code>is_deleted</code> flags (
            {storageMode === 'full'
              ? 'raw Discord message backup Data/*.json files merge cleanly without overwriting deleted history'
              : 'Codex skeleton history stays intact'}
            ), unselected previously synced categories and deleted channels remain preserved, and
            user message counts are recalculated idempotently.
          </p>
        </div>
      </Modal>

      {/* Maintenance Action Confirmation Modal */}
      {maintenanceModalConfig && (
        <Modal
          isOpen={true}
          onClose={() => {
            if (!maintenanceBusy) setPendingMaintenanceAction(null);
          }}
          title={
            <div className="flex-row items-center gap-xs">
              <AlertTriangle size={18} style={{ color: 'var(--warning)' }} />
              <span>{maintenanceModalConfig.title}</span>
            </div>
          }
          size="md"
          closeOnBackdropClick={!maintenanceBusy}
          footer={
            <div className="flex-row items-center justify-end gap-sm">
              <Button
                variant="ghost"
                onClick={() => setPendingMaintenanceAction(null)}
                disabled={maintenanceBusy}
              >
                Cancel
              </Button>
              <Button
                variant="danger"
                onClick={handleConfirmMaintenance}
                loading={maintenanceBusy}
                disabled={maintenanceBusy}
              >
                {maintenanceModalConfig.confirmLabel}
              </Button>
            </div>
          }
        >
          <p className="text-md text-primary m-0" style={{ lineHeight: 1.5 }}>
            {maintenanceModalConfig.body}
          </p>
        </Modal>
      )}

      {/* Configuration Modal */}
      {canManageBackup && isFormOpen && (
        <BackupForm
          backupId={backupId}
          initialConfig={backupConfig}
          globalConfig={globalConfig}
          backupCategories={Array.isArray(backupInfo.categories) ? backupInfo.categories : undefined}
          syncStatus={syncStatus}
          roleLevel={effectiveRoleLevel}
          isModal={true}
          onStart={() => {
            setIsFormOpen(false);
            markOptimisticSyncing();
            fetchBackupConfig();
            fetchLogs(false);
            setTimeout(refreshStatus, 1000);
          }}
          onSave={savedConfig => {
            setBackupConfig(savedConfig);
            setIsFormOpen(false);
            refreshStatus();
            onRefreshSummary?.();
          }}
          onArchived={() => {
            setIsFormOpen(false);
            fetchBackupConfig();
            refreshStatus();
            onRefreshSummary?.();
            fetchLogs(false);
          }}
          onCancel={() => setIsFormOpen(false)}
        />
      )}
    </div>
  );
};
