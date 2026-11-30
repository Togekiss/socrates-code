import { useEffect, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { api } from '../api';
import {
  Archive,
  ChevronDown,
  ChevronRight,
  Database,
  Folder,
  Hash,
  HardDrive,
  MessageSquare,
  Calendar,
  PauseCircle,
  Users,
  Clock,
  AlertCircle,
  CheckCircle,
  AlertTriangle,
  UserCheck,
  MessageSquareCode,
  ExternalLink,
  X,
} from 'lucide-react';
import type { BackupCategory, BackupChannelSummary, BackupInfo, CurationSummary, IndexedKind } from '../types';
import type { TabType } from './Sidebar';
import { AiDisclosure } from './AiDisclosure';
import { PanelSurface, StatCard, DataCard, Badge, Button } from './ui';
import { getRoleLevel, ROLE_LEVELS } from '../utils/rbac';
import { calcCompletionPct } from '../utils/formatters';

interface StatusTabProps {
  backupId: string | null;
  setTab: (tab: TabType) => void;
  curationSummary?: CurationSummary | null;
  backupInfo?: BackupInfo | null;
  backupError?: string | null;
  isLoading?: boolean;
  roleLevel?: number;
  onUpgrade?: () => void;
  isUpgrading?: boolean;
}

const getCount = (numVal?: number, fallback?: number | unknown[]): number => {
  if (typeof numVal === 'number') return numVal;
  if (typeof fallback === 'number') return fallback;
  if (Array.isArray(fallback)) return fallback.length;
  return 0;
};

export const StatusTab = ({
  backupId,
  setTab,
  curationSummary: parentSummary,
  backupInfo: parentInfo,
  backupError: parentError,
  isLoading: parentLoading,
  roleLevel: propRoleLevel,
  onUpgrade,
  isUpgrading,
}: StatusTabProps) => {
  const navigate = useNavigate();
  const isParentManaged = parentInfo !== undefined || parentError !== undefined || parentLoading !== undefined;
  const [info, setInfo] = useState<BackupInfo | null>(parentInfo ?? null);
  const [summary, setSummary] = useState<CurationSummary | null>(parentSummary ?? null);
  const [numWriters, setNumWriters] = useState<number>(parentInfo?.number_of_writers ?? 0);
  const [error, setError] = useState<string | null>(parentError ?? null);
  const [activeHierarchyView, setActiveHierarchyView] = useState<'categories' | 'channels' | 'threads' | null>(null);
  const [expandedCategories, setExpandedCategories] = useState<Record<string, boolean>>({});
  const [expandedChannels, setExpandedChannels] = useState<Record<string, boolean>>({});

  useEffect(() => {
    setActiveHierarchyView(null);
    setExpandedCategories({});
    setExpandedChannels({});
  }, [backupId]);

  useEffect(() => {
    if (!backupId || isParentManaged) return;
    let cancelled = false;
    setInfo(null);
    setSummary(null);
    setNumWriters(0);
    setError(null);

    api
      .getBackupInfo(backupId)
      .then(res => {
        if (!cancelled) setInfo(res);
      })
      .catch(err => {
        if (!cancelled) setError(err?.message || 'Failed to load backup state.');
      });

    api
      .getCurationSummary(backupId)
      .then(res => {
        if (!cancelled) setSummary(res);
      })
      .catch(() => null);

    return () => {
      cancelled = true;
    };
  }, [backupId, isParentManaged]);

  useEffect(() => {
    if (!isParentManaged) return;
    setInfo(parentInfo ?? null);
    setSummary(parentSummary ?? null);
    setError(parentError ?? null);
    setNumWriters(parentInfo?.number_of_writers ?? 0);
  }, [isParentManaged, parentInfo, parentSummary, parentError]);

  const infoId = info?.id;
  const infoWritersCount = info?.number_of_writers;
  useEffect(() => {
    if (!backupId || !infoId || typeof infoWritersCount === 'number') return;
    let cancelled = false;
    api
      .getWriters(backupId)
      .then(w => {
        if (!cancelled) setNumWriters(Array.isArray(w) ? w.length : 0);
      })
      .catch(() => {
        if (!cancelled) setNumWriters(0);
      });
    return () => {
      cancelled = true;
    };
  }, [backupId, infoId, infoWritersCount]);

  if (!backupId) {
    return (
      <div className="empty-state">
        <Database size={48} className="empty-state-icon" />
        <h2 className="empty-state-title">Please select a backup</h2>
        <p className="empty-state-desc">
          Please select a backup from the dropdown menu to view its status.
        </p>
      </div>
    );
  }

  if (error) {
    return (
      <div className="banner-danger">
        <div className="banner-content">
          <AlertCircle size={28} className="flex-shrink-0" />
          <div>
            <h3 className="banner-title">Error Loading Backup</h3>
            <p className="banner-subtitle">{error}</p>
          </div>
        </div>
      </div>
    );
  }

  if (!info) {
    return (
      <PanelSurface className="text-secondary" style={{ padding: '2rem' }}>
        Loading status...
      </PanelSurface>
    );
  }

  const effectiveRoleLevel = propRoleLevel ?? info.role_level ?? getRoleLevel(info.effective_role);
  const canCurate = effectiveRoleLevel >= ROLE_LEVELS.curator;
  const canManageBackup = effectiveRoleLevel >= ROLE_LEVELS.server_admin;
  const title = info.name || info.server_name || backupId;
  const numScenes = getCount(info.number_of_scenes, info.scenes);
  const numSessions = info.number_of_sessions ?? 0;
  const numEvents = info.number_of_events ?? 0;
  const numCharacters = getCount(info.number_of_characters, info.characters);
  const numWritersVal = info.number_of_writers ?? numWriters;
  const numCategories = getCount(info.number_of_categories, info.categories);
  const numChannels = getCount(info.number_of_channels, info.channels);
  const numThreads = getCount(info.number_of_threads, info.threads);
  const storageMode = info.storage_mode || 'backupless';
  const activeSyncMode = info.active_sync_mode ?? null;
  const syncStatus = info.sync_status ?? (info.status === 'running' ? 'syncing' : info.status === 'failed' ? 'failed' : 'idle');
  const channelsTotal = info.channels_total ?? 0;
  const channelsDone = info.channels_done ?? 0;
  const progressPct = calcCompletionPct(channelsDone, channelsTotal);
  const isSyncing = syncStatus === 'syncing' || info.status === 'running';
  const isPaused = syncStatus === 'paused';
  const isFailed = !isSyncing && !isPaused && (syncStatus === 'failed' || info.status === 'failed');
  const isSyncedReady = !isSyncing && !isPaused && !isFailed && (Boolean(info.last_synced_at) || info.status === 'success');
  const categoryList: BackupCategory[] = Array.isArray(info.categories) ? info.categories : [];

  const syncModeVerb =
    activeSyncMode === 'archive'
      ? 'Archiving'
      : activeSyncMode === 'refresh_discord'
      ? 'Refreshing history'
      : 'Syncing';

  const formatIndexedKindLabel = (kind?: IndexedKind | null): string | null => {
    if (kind === 'event') return 'Event';
    if (kind === 'session') return 'Chat Session';
    if (kind === 'scene') return 'Scene';
    return null;
  };

  const inferCategoryKind = (cat: BackupCategory): IndexedKind | null => {
    if (cat.indexed_kind) return cat.indexed_kind;
    if ((cat.number_of_events ?? 0) > 0) return 'event';
    if ((cat.number_of_sessions ?? 0) > 0) return 'session';
    if ((cat.number_of_scenes ?? 0) > 0) return 'scene';
    const firstTyped = (cat.channels || []).find(ch => Boolean(ch.indexed_kind))?.indexed_kind;
    return firstTyped ?? null;
  };

  const formatKindCountLabel = (
    kind: IndexedKind | null | undefined,
    scenesCount?: number,
    sessionsCount?: number,
    eventsCount?: number
  ): string => {
    if (kind === 'event') {
      const n = eventsCount ?? 0;
      return `${n.toLocaleString()} ${n === 1 ? 'event scene' : 'event scenes'}`;
    }
    if (kind === 'session') {
      const n = sessionsCount ?? 0;
      return `${n.toLocaleString()} ${n === 1 ? 'chat session' : 'chat sessions'}`;
    }
    const n = scenesCount ?? 0;
    return `${n.toLocaleString()} ${n === 1 ? 'scene' : 'scenes'}`;
  };

  const openHierarchyView = (mode: 'categories' | 'channels' | 'threads') => {
    if (categoryList.length === 0) return;
    if (activeHierarchyView === mode) {
      setActiveHierarchyView(null);
      return;
    }
    setActiveHierarchyView(mode);
    if (mode === 'categories') {
      setExpandedCategories({});
      setExpandedChannels({});
      return;
    }
    const nextCats: Record<string, boolean> = {};
    const nextChans: Record<string, boolean> = {};
    for (const cat of categoryList) {
      nextCats[cat.id] = true;
      if (mode === 'threads') {
        for (const ch of cat.channels || []) {
          if ((ch.threads || []).length > 0) {
            nextChans[ch.id] = true;
          }
        }
      }
    }
    setExpandedCategories(nextCats);
    setExpandedChannels(nextChans);
  };

  const renderChannelEntry = (
    entry: BackupChannelSummary,
    isThread: boolean = false,
    fallbackKind: IndexedKind | null = null
  ) => {
    const effectiveKind = entry.indexed_kind ?? fallbackKind;
    const kindLabel = formatIndexedKindLabel(effectiveKind);
    const threads = entry.threads || [];
    const hasThreads = !isThread && threads.length > 0;
    const isChanExpanded = hasThreads ? Boolean(expandedChannels[entry.id]) : false;
    const countLabel = formatKindCountLabel(
      effectiveKind,
      entry.number_of_scenes,
      entry.number_of_sessions,
      entry.number_of_events
    );
    return (
      <div
        key={`${isThread ? 'thread' : 'chan'}-${entry.id}`}
        onClick={
          hasThreads
            ? () =>
                setExpandedChannels(prev => ({
                  ...prev,
                  [entry.id]: !prev[entry.id],
                }))
            : undefined
        }
        role={hasThreads ? 'button' : undefined}
        tabIndex={hasThreads ? 0 : undefined}
        onKeyDown={
          hasThreads
            ? e => {
                if (e.key === 'Enter' || e.key === ' ') {
                  e.preventDefault();
                  setExpandedChannels(prev => ({
                    ...prev,
                    [entry.id]: !prev[entry.id],
                  }));
                }
              }
            : undefined
        }
        style={{
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'space-between',
          flexWrap: 'wrap',
          gap: '0.45rem',
          padding: '0.4rem 0.65rem',
          paddingLeft: isThread ? '1.75rem' : '0.65rem',
          borderRadius: 'var(--radius-sm)',
          background: isThread ? 'rgba(0, 0, 0, 0.14)' : 'var(--bg-secondary)',
          border: '1px solid var(--border-subtle)',
          cursor: hasThreads ? 'pointer' : undefined,
        }}
      >
        <div className="flex-row items-center gap-xs flex-wrap" style={{ minWidth: 0 }}>
          {hasThreads &&
            (isChanExpanded ? (
              <ChevronDown size={13} className="text-muted" style={{ flexShrink: 0 }} />
            ) : (
              <ChevronRight size={13} className="text-muted" style={{ flexShrink: 0 }} />
            ))}
          {isThread ? (
            <span className="text-muted flex-row items-center gap-xs" style={{ fontSize: '0.8rem' }}>
              ↳ <MessageSquare size={12} />
            </span>
          ) : (
            <Hash size={13} className="text-accent" style={{ flexShrink: 0 }} />
          )}
          <span
            className="text-primary"
            style={{ fontSize: '0.85rem', fontWeight: isThread ? 500 : 600 }}
          >
            {isThread ? entry.name : `#${entry.name}`}
          </span>

          {kindLabel && (
            <Badge
              variant={
                effectiveKind === 'event'
                  ? 'accent'
                  : effectiveKind === 'session'
                  ? 'info'
                  : 'neutral'
              }
            >
              {kindLabel}
            </Badge>
          )}

          {entry.is_deleted && (
            <Badge variant="danger" title="Channel or thread was deleted on Discord">
              <AlertTriangle size={11} />
              <span>Deleted on Discord</span>
            </Badge>
          )}

          {entry.is_excluded_move && (
            <Badge
              variant="warning"
              title="Channel was moved on Discord into a never-synced excluded category"
            >
              <AlertTriangle size={11} />
              <span>Moved to excluded category</span>
            </Badge>
          )}
        </div>

        <span className="text-muted" style={{ fontSize: '0.75rem' }}>
          {(entry.number_of_messages ?? 0).toLocaleString()} msgs · {countLabel}
          {hasThreads ? ` · ${threads.length.toLocaleString()} ${threads.length === 1 ? 'thread' : 'threads'}` : ''}
        </span>
      </div>
    );
  };

  return (
    <div className="status-tab flex-col gap-xl">
      <PanelSurface className="flex-col gap-xl">
        {/* Header */}
        <div className="flex-row items-center justify-between flex-wrap gap-lg">
          <div>
            <h2 style={{ fontSize: '1.5rem', margin: 0, color: 'var(--text-primary)' }}>{title}</h2>
            <span style={{ fontSize: '0.85rem', color: 'var(--text-muted)' }}>ID: {backupId}</span>
          </div>

          <div className="flex-row items-center gap-sm flex-wrap">
            <Badge
              variant={
                storageMode === 'full'
                  ? 'info'
                  : storageMode === 'offline'
                  ? 'neutral'
                  : 'accent'
              }
            >
              {storageMode === 'full' ? (
                <HardDrive size={14} />
              ) : storageMode === 'offline' ? (
                <Archive size={14} />
              ) : (
                <Database size={14} />
              )}
              <span>
                {storageMode === 'full'
                  ? 'Full Backup'
                  : storageMode === 'offline'
                  ? 'Offline / Archived'
                  : 'Backupless'}
              </span>
            </Badge>

            {info.schema_version !== undefined && info.schema_version !== null && (
              <Badge variant={info.is_schema_outdated ? 'danger' : 'success'}>
                <Database size={14} />
                <span>
                  {info.is_schema_outdated
                    ? `Schema v${info.schema_version} (Outdated)`
                    : `Schema v${info.schema_version}`}
                </span>
              </Badge>
            )}

            {info.is_schema_outdated && onUpgrade && canManageBackup && (
              <Button
                variant="danger"
                size="sm"
                onClick={onUpgrade}
                loading={isUpgrading}
              >
                Upgrade Database
              </Button>
            )}

            <Badge
              variant={
                isSyncedReady
                  ? 'success'
                  : isFailed
                  ? 'danger'
                  : isSyncing
                  ? 'accent'
                  : 'warning'
              }
            >
              {isSyncedReady ? (
                <CheckCircle size={14} />
              ) : isFailed ? (
                <AlertCircle size={14} />
              ) : isPaused ? (
                <PauseCircle size={14} />
              ) : (
                <Clock size={14} className={isSyncing ? 'animate-spin' : ''} />
              )}
              <span>
                {isSyncing
                  ? channelsTotal > 0
                    ? `${syncModeVerb} (${channelsDone}/${channelsTotal})`
                    : syncModeVerb
                  : isPaused
                  ? `Paused (${channelsDone}/${channelsTotal})`
                  : isFailed
                  ? 'Sync Failed'
                  : isSyncedReady
                  ? storageMode === 'offline'
                    ? 'Offline Ready'
                    : 'Ready'
                  : 'Not Synced'}
              </span>
            </Badge>
          </div>
        </div>

        {(isSyncing || isPaused || (isFailed && info.sync_error)) && (
          <div
            className={isFailed ? 'banner-danger' : 'banner-info'}
            style={{ padding: '0.65rem 0.9rem' }}
          >
            <div className="flex-col gap-xs w-full">
              <div className="flex-row items-center justify-between flex-wrap gap-sm">
                <span className="text-sm font-semibold">
                  {isSyncing
                    ? `${syncModeVerb}: ${channelsDone} / ${channelsTotal} channels (${progressPct}%)`
                    : isPaused
                    ? `Paused at ${channelsDone} / ${channelsTotal} channels (${progressPct}%)`
                    : info.sync_error || 'Last sync failed.'}
                </span>
                {canManageBackup && (
                  <Button variant="secondary" size="xs" onClick={() => setTab('run')}>
                    Open Sync Controls
                  </Button>
                )}
              </div>
              {channelsTotal > 0 && (isSyncing || isPaused) && (
                <div
                  style={{
                    width: '100%',
                    height: '6px',
                    borderRadius: '999px',
                    background: 'rgba(255,255,255,0.12)',
                    overflow: 'hidden',
                  }}
                >
                  <div
                    style={{
                      width: `${progressPct}%`,
                      height: '100%',
                      background: isPaused ? 'var(--warning)' : 'var(--accent-primary)',
                    }}
                  />
                </div>
              )}
            </div>
          </div>
        )}

        {/* Dataset Statistics */}
        <div>
          <h3 className="sidebar-group-title" style={{ padding: 0, marginBottom: '0.75rem' }}>
            Dataset Overview
          </h3>
          <div className="stat-cards-grid">
            <StatCard
              label="Categories"
              value={numCategories}
              icon={<Folder size={18} />}
              onClick={categoryList.length > 0 ? () => openHierarchyView('categories') : undefined}
              className={activeHierarchyView === 'categories' ? 'stat-card--active' : undefined}
            />
            <StatCard
              label="Channels"
              value={numChannels}
              icon={<Hash size={18} />}
              onClick={categoryList.length > 0 ? () => openHierarchyView('channels') : undefined}
              className={activeHierarchyView === 'channels' ? 'stat-card--active' : undefined}
            />
            <StatCard
              label="Threads"
              value={numThreads}
              icon={<MessageSquare size={18} />}
              onClick={categoryList.length > 0 ? () => openHierarchyView('threads') : undefined}
              className={activeHierarchyView === 'threads' ? 'stat-card--active' : undefined}
            />
            <StatCard
              label="Scenes"
              value={numScenes}
              icon={<Database size={18} />}
              onClick={numScenes > 0 ? () => setTab('scenes') : undefined}
            />
            <StatCard
              label="Chat Sessions"
              value={numSessions}
              icon={<MessageSquare size={18} />}
              onClick={numSessions > 0 ? () => setTab('chat_sessions') : undefined}
            />
            <StatCard
              label="Events"
              value={numEvents}
              icon={<Calendar size={18} />}
              onClick={numEvents > 0 ? () => setTab('events') : undefined}
            />
            <StatCard
              label="Characters"
              value={numCharacters}
              icon={<Users size={18} />}
              onClick={numCharacters > 0 ? () => setTab('characters') : undefined}
            />
            <StatCard
              label="Writers"
              value={numWritersVal}
              icon={<UserCheck size={18} />}
              onClick={numWritersVal > 0 ? () => setTab('writers') : undefined}
            />
          </div>
        </div>

        {/* Pending Role Changes Notice */}
        {info.has_pending_role_changes && canManageBackup && (
          <div className="banner-warning mb-0" style={{ padding: '0.65rem 0.9rem' }} role="status">
            <div className="flex-row items-center gap-xs">
              <AlertTriangle size={16} style={{ flexShrink: 0 }} />
              <span className="text-sm">
                Category role configuration changes are pending re-index. Run{' '}
                <strong>Offline Re-index</strong>
                {storageMode !== 'offline' ? ' or Sync Updates' : ''} from Pipeline &amp; Run.
              </span>
            </div>
            <Button variant="warning" size="xs" onClick={() => setTab('run')}>
              Open Pipeline &amp; Run
            </Button>
          </div>
        )}

        {/* Synced Categories & Channels Tree (shown only when Categories/Channels/Threads card clicked) */}
        {activeHierarchyView !== null && categoryList.length > 0 && (
          <div>
            <div className="flex-row items-center justify-between flex-wrap gap-sm" style={{ marginBottom: '0.75rem' }}>
              <h3 className="sidebar-group-title" style={{ padding: 0, margin: 0 }}>
                Categories &amp; Channels
              </h3>
              <Button variant="secondary" size="xs" onClick={() => setActiveHierarchyView(null)} icon={<X size={12} />}>
                Hide
              </Button>
            </div>
            <div
              className="flex-col gap-sm"
              style={{ maxHeight: '440px', overflowY: 'auto', paddingRight: '0.25rem' }}
            >
              {categoryList.map(cat => {
                const channels = cat.channels || [];
                const isCatExpanded = Boolean(expandedCategories[cat.id]);
                const catKind = inferCategoryKind(cat);
                const catCountLabel = formatKindCountLabel(
                  catKind,
                  cat.number_of_scenes,
                  cat.number_of_sessions,
                  cat.number_of_events
                );
                return (
                  <div
                    key={cat.id}
                    style={{
                      background: 'var(--bg-tertiary)',
                      border: '1px solid var(--border-color)',
                      borderRadius: 'var(--radius-md)',
                      padding: '0.75rem 0.9rem',
                      display: 'flex',
                      flexDirection: 'column',
                      gap: '0.45rem',
                    }}
                  >
                    <div
                      className="flex-row items-center justify-between flex-wrap gap-xs"
                      role={channels.length > 0 ? 'button' : undefined}
                      tabIndex={channels.length > 0 ? 0 : undefined}
                      onClick={
                        channels.length > 0
                          ? () =>
                              setExpandedCategories(prev => ({
                                ...prev,
                                [cat.id]: !prev[cat.id],
                              }))
                          : undefined
                      }
                      onKeyDown={
                        channels.length > 0
                          ? e => {
                              if (e.key === 'Enter' || e.key === ' ') {
                                e.preventDefault();
                                setExpandedCategories(prev => ({
                                  ...prev,
                                  [cat.id]: !prev[cat.id],
                                }));
                              }
                            }
                          : undefined
                      }
                      style={{ cursor: channels.length > 0 ? 'pointer' : undefined }}
                    >
                      <div className="flex-row items-center gap-xs flex-wrap">
                        {channels.length > 0 &&
                          (isCatExpanded ? (
                            <ChevronDown size={14} className="text-muted" />
                          ) : (
                            <ChevronRight size={14} className="text-muted" />
                          ))}
                        <Folder size={15} className="text-accent" />
                        <strong className="text-primary" style={{ fontSize: '0.92rem' }}>
                          {cat.name}
                        </strong>
                        {cat.is_deleted && (
                          <Badge variant="danger" title="Category was deleted on Discord">
                            <AlertTriangle size={11} />
                            <span>Deleted on Discord</span>
                          </Badge>
                        )}
                      </div>
                      <span className="text-muted" style={{ fontSize: '0.78rem' }}>
                        {(cat.number_of_channels ?? channels.length).toLocaleString()} channels · {catCountLabel}
                      </span>
                    </div>

                    {isCatExpanded && channels.length > 0 && (
                      <div className="flex-col gap-xs" style={{ marginTop: '0.15rem' }}>
                        {channels.map(chan => {
                          const chanThreads = chan.threads || [];
                          const isChanExpanded = Boolean(expandedChannels[chan.id]);
                          const chanKindFallback = chan.indexed_kind ?? catKind;
                          return (
                            <div key={chan.id} className="flex-col gap-xs">
                              {renderChannelEntry(chan, false, catKind)}
                              {isChanExpanded &&
                                chanThreads.map(thr => renderChannelEntry(thr, true, chanKindFallback))}
                            </div>
                          );
                        })}
                      </div>
                    )}
                  </div>
                );
              })}
            </div>
          </div>
        )}

        {/* Curation & Review Queues Dashboard */}
        {summary && canCurate && (
          <div>
            <h3 className="sidebar-group-title" style={{ padding: 0, marginBottom: '0.75rem' }}>
              Curation &amp; Review Queues
            </h3>
            <div className="curation-summary-grid">
              <DataCard
                accent="danger"
                onClick={() => setTab('scene_issues')}
                tabIndex={0}
                role="button"
                style={{ cursor: 'pointer' }}
              >
                <div className="flex-row items-center justify-between" style={{ color: 'var(--danger-text)', marginBottom: '0.5rem', fontSize: '0.9rem', fontWeight: 600 }}>
                  <span className="flex-row items-center gap-xs">
                    <AlertTriangle size={16} /> Scene Issues
                  </span>
                  <ExternalLink size={14} />
                </div>
                <div style={{ fontSize: '1.75rem', fontWeight: 700, color: 'var(--danger-text)' }}>
                  {summary.unresolved_issues}
                </div>
                <div className="stat-card-subtext" style={{ marginTop: '0.25rem' }}>
                  {summary.unresolved_issues === 1 ? '1 unresolved issue' : `${summary.unresolved_issues} unresolved issues`}
                </div>
              </DataCard>

              <DataCard
                accent="warning"
                onClick={() => setTab('flagged_messages')}
                tabIndex={0}
                role="button"
                style={{ cursor: 'pointer' }}
              >
                <div className="flex-row items-center justify-between" style={{ color: 'var(--warning-text)', marginBottom: '0.5rem', fontSize: '0.9rem', fontWeight: 600 }}>
                  <span className="flex-row items-center gap-xs">
                    <MessageSquareCode size={16} /> Flagged Messages
                  </span>
                  <ExternalLink size={14} />
                </div>
                <div style={{ fontSize: '1.75rem', fontWeight: 700, color: 'var(--warning-text)' }}>
                  {summary.flagged_messages}
                </div>
                <div className="stat-card-subtext" style={{ marginTop: '0.25rem' }}>
                  Non-tupper dialogue to review
                </div>
              </DataCard>

              <DataCard
                accent="accent"
                onClick={() => setTab('writers')}
                tabIndex={0}
                role="button"
                style={{ cursor: 'pointer' }}
              >
                <div className="flex-row items-center justify-between" style={{ color: 'var(--accent-secondary)', marginBottom: '0.5rem', fontSize: '0.9rem', fontWeight: 600 }}>
                  <span className="flex-row items-center gap-xs">
                    <UserCheck size={16} /> Unlinked Writers
                  </span>
                  <ExternalLink size={14} />
                </div>
                <div style={{ fontSize: '1.75rem', fontWeight: 700, color: 'var(--accent-secondary)' }}>
                  {summary.unlinked_writers}
                </div>
                <div className="stat-card-subtext" style={{ marginTop: '0.25rem' }}>
                  Writers with no Discord ID linked
                </div>
              </DataCard>

              <DataCard
                accent="accent"
                onClick={() => navigate('/characters?unassigned=1')}
                tabIndex={0}
                role="button"
                style={{ cursor: 'pointer' }}
              >
                <div className="flex-row items-center justify-between" style={{ color: 'var(--text-primary)', marginBottom: '0.5rem', fontSize: '0.9rem', fontWeight: 600 }}>
                  <span className="flex-row items-center gap-xs">
                    <Users size={16} /> Unassigned Chars
                  </span>
                  <ExternalLink size={14} />
                </div>
                <div style={{ fontSize: '1.75rem', fontWeight: 700, color: 'var(--text-primary)' }}>
                  {summary.unassigned_characters}
                </div>
                <div className="stat-card-subtext" style={{ marginTop: '0.25rem' }}>
                  Characters without a writer
                </div>
              </DataCard>
            </div>
          </div>
        )}

        <div style={{ fontSize: '0.85rem', color: 'var(--text-muted)', textAlign: 'right' }}>
          Last synced: {info.last_synced_at ? new Date(info.last_synced_at).toLocaleString() : info.last_run ? new Date(info.last_run).toLocaleString() : info.updated_at ? new Date(info.updated_at).toLocaleString() : 'Never'}
        </div>
      </PanelSurface>

      <AiDisclosure />
    </div>
  );
};
