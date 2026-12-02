import React, { useState, useEffect, useRef, useCallback } from 'react';
import {
  BrowserRouter,
  Routes,
  Route,
  Navigate,
  useNavigate,
} from 'react-router-dom';
import { api } from '@/api';
import {
  Database,
  LogIn,
  Loader2,
  AlertTriangle,
  PlusCircle,
} from 'lucide-react';
import { AccessDeniedState } from '@/components/layout/AccessDeniedState';
import { AppShell } from '@/components/layout/AppShell';
import { ErrorBoundary } from '@/components/layout/ErrorBoundary';
import { AdminTab } from '@/features/admin/AdminTab';
import { NewBackupTab } from '@/features/backup/NewBackupTab';
import { RunTab } from '@/features/backup/RunTab';
import { CharactersTab } from '@/features/characters/CharactersTab';
import { FlaggedMessagesTab } from '@/features/flagged-messages/FlaggedMessagesTab';
import { AuthCallback } from '@/features/landing/AuthCallback';
import { StatusTab } from '@/features/landing/StatusTab';
import { SceneIssuesTab } from '@/features/scene-issues/SceneIssuesTab';
import { ChatSessionsTab } from '@/features/scenes/ChatSessionsTab';
import { EventsTab } from '@/features/scenes/EventsTab';
import { ScenesTab } from '@/features/scenes/ScenesTab';
import { UsersTab } from '@/features/users/UsersTab';
import { WritersTab } from '@/features/writers/WritersTab';
import type { BackupInfo, CurationSummary, MyWriter, TabType, User } from '@/types';
import { getEffectiveRole, getEffectiveRoleLevel, ROLE_LEVELS } from '@/utils/rbac';

function RequireBackup({
  backupId,
  backups,
  isInstanceAdmin = false,
  onSelectBackup,
  children,
}: {
  backupId: string | null;
  backups: BackupInfo[];
  isInstanceAdmin?: boolean;
  onSelectBackup: (id: string | null) => void;
  children: React.ReactNode;
}) {
  const navigate = useNavigate();

  if (!backupId) {
    return (
      <div className="empty-state">
        <Database size={48} className="empty-state-icon" />
        <h3 className="empty-state-title">No Backup Selected</h3>
        <p className="empty-state-desc">
          Please select an active backup to explore this section, or create a new backup if you
          have not set one up yet.
        </p>
        {backups.length > 0 ? (
          <div className="flex-row items-center gap-sm">
            <select
              className="select select-sm"
              value=""
              onChange={e => onSelectBackup(e.target.value || null)}
            >
              <option value="">-- Choose a Backup --</option>
              {backups.map(b => {
                const id = b.id || b.backup_id;
                const label = b.name || b.backup_name || b.server_name || id;
                return (
                  <option key={id} value={id}>
                    {label}
                  </option>
                );
              })}
            </select>
          </div>
        ) : isInstanceAdmin ? (
          <button
            type="button"
            className="btn btn-primary"
            onClick={() => navigate('/backups/new')}
          >
            <PlusCircle size={16} /> Create New Backup
          </button>
        ) : null}
      </div>
    );
  }

  return <>{children}</>;
}

function AppContent() {
  const navigate = useNavigate();

  const [backups, setBackups] = useState<BackupInfo[]>([]);
  const [selectedBackupId, setSelectedBackupId] = useState<string | null>(null);
  const [user, setUser] = useState<User | null>(null);
  const [isLoadingAuth, setIsLoadingAuth] = useState<boolean>(true);
  const [curationSummary, setCurationSummary] = useState<CurationSummary | null>(null);
  const [backupInfo, setBackupInfo] = useState<BackupInfo | null>(null);
  const [backupError, setBackupError] = useState<string | null>(null);
  const [isLoadingBackup, setIsLoadingBackup] = useState<boolean>(false);
  const [myWriter, setMyWriter] = useState<MyWriter | null>(null);
  const [isUpgrading, setIsUpgrading] = useState(false);
  const [statusPollTick, setStatusPollTick] = useState(0);
  const activeBackupIdRef = useRef<string | null>(selectedBackupId);
  const lastLoadedBackupIdRef = useRef<string | null>(null);
  const statusPollInFlightRef = useRef(false);
  const wasBackupRunningRef = useRef(false);

  useEffect(() => {
    activeBackupIdRef.current = selectedBackupId;
    wasBackupRunningRef.current = false;
    statusPollInFlightRef.current = false;
  }, [selectedBackupId]);

  const handleSelectBackup = useCallback((id: string | null) => {
    activeBackupIdRef.current = id;
    setSelectedBackupId(id);
    if (id) {
      sessionStorage.setItem('socrates_selected_backup', id);
    } else {
      sessionStorage.removeItem('socrates_selected_backup');
    }
  }, []);

  const refreshSummary = useCallback(() => {
    const targetId = selectedBackupId;
    if (!targetId) {
      lastLoadedBackupIdRef.current = null;
      setCurationSummary(null);
      setBackupInfo(null);
      setBackupError(null);
      setIsLoadingBackup(false);
      setMyWriter(null);
      return;
    }

    const isBackupSwitch = lastLoadedBackupIdRef.current !== targetId;
    if (isBackupSwitch) {
      lastLoadedBackupIdRef.current = targetId;
      setCurationSummary(null);
      setBackupInfo(null);
      setBackupError(null);
      setMyWriter(null);
      setIsLoadingBackup(true);
    }

    let infoErrorMsg: string | null = null;

    Promise.all([
      api.getCurationSummary(targetId).catch(() => null),
      api.getBackupInfo(targetId).catch((err: unknown) => {
        infoErrorMsg =
          err && typeof err === 'object' && 'message' in err && typeof (err as Error).message === 'string'
            ? (err as Error).message
            : 'Failed to load backup state.';
        return null;
      }),
      api.getMyWriter(targetId).catch(() => null),
    ]).then(([summaryRes, infoRes, writerRes]) => {
      if (activeBackupIdRef.current !== targetId) return;
      setCurationSummary(summaryRes);
      setBackupInfo(infoRes);
      setBackupError(infoRes ? null : infoErrorMsg);
      setMyWriter(writerRes);
      setIsLoadingBackup(false);
    });
  }, [selectedBackupId]);

  const handleBackupInfoChange = useCallback(
    (updatedInfo: BackupInfo) => {
      if (activeBackupIdRef.current === selectedBackupId) {
        setBackupInfo(updatedInfo);
        setBackupError(null);
      }
    },
    [selectedBackupId]
  );

  const pollBackupStatus = useCallback(() => {
    const targetId = activeBackupIdRef.current;
    if (!targetId || statusPollInFlightRef.current) return;

    statusPollInFlightRef.current = true;
    api
      .getBackupInfo(targetId)
      .then(infoRes => {
        if (activeBackupIdRef.current !== targetId) return;
        setBackupInfo(infoRes);
        setBackupError(null);
        setStatusPollTick(prev => prev + 1);
      })
      .catch(err => {
        // Keep previous backupInfo intact on transient 429/network errors
        console.warn('Lightweight backup status poll failed:', err);
      })
      .finally(() => {
        statusPollInFlightRef.current = false;
      });
  }, []);

  const isBackupRunning = Boolean(
    backupInfo &&
      (backupInfo.sync_status === 'syncing' ||
        backupInfo.status === 'running' ||
        Object.values(backupInfo.steps ?? {}).some(s => s === 'running'))
  );

  // Guard against closing/reloading browser tab while a Cloud Run pipeline step is executing
  useEffect(() => {
    if (!isBackupRunning && !isUpgrading) return;
    const handleBeforeUnload = (event: BeforeUnloadEvent) => {
      event.preventDefault();
      event.returnValue = '';
    };
    window.addEventListener('beforeunload', handleBeforeUnload);
    return () => window.removeEventListener('beforeunload', handleBeforeUnload);
  }, [isBackupRunning, isUpgrading]);

  useEffect(() => {
    if (!selectedBackupId) {
      wasBackupRunningRef.current = false;
      return;
    }

    if (isBackupRunning) {
      wasBackupRunningRef.current = true;
      const interval = setInterval(() => {
        pollBackupStatus();
      }, 3000);
      return () => clearInterval(interval);
    }

    if (wasBackupRunningRef.current) {
      wasBackupRunningRef.current = false;
      refreshSummary();
    }
  }, [selectedBackupId, isBackupRunning, pollBackupStatus, refreshSummary]);

  const handleUpgradeDatabase = async () => {
    if (!selectedBackupId || isUpgrading) return;
    setIsUpgrading(true);
    try {
      await api.upgradeBackup(selectedBackupId);
      refreshSummary();
    } catch (err) {
      console.error('Failed to upgrade database:', err);
    } finally {
      setIsUpgrading(false);
    }
  };

  useEffect(() => {
    refreshSummary();
  }, [selectedBackupId, refreshSummary]);

  // Initial user authentication and backup validation guard
  useEffect(() => {
    api
      .getMe()
      .then(res => {
        if (res && res.user) {
          setUser(res.user);
          api
            .getBackups()
            .then(data => {
              const list = Array.isArray(data) ? data : [];
              setBackups(list);

              // Strictly validate stored backup ID against authorized backups
              const storedId = sessionStorage.getItem('socrates_selected_backup');
              const isValidStored = storedId && list.some(b => (b.id || b.backup_id) === storedId);

              if (isValidStored) {
                setSelectedBackupId(storedId);
              } else if (list.length > 0) {
                const fallbackId = list[0].id || list[0].backup_id || null;
                setSelectedBackupId(fallbackId);
                if (fallbackId) {
                  sessionStorage.setItem('socrates_selected_backup', fallbackId);
                }
              } else {
                setSelectedBackupId(null);
                sessionStorage.removeItem('socrates_selected_backup');
              }
            })
            .catch(console.error);
        } else {
          setUser(null);
          setBackups([]);
          setSelectedBackupId(null);
          sessionStorage.removeItem('socrates_selected_backup');
        }
      })
      .catch(() => {
        setUser(null);
        setBackups([]);
        setSelectedBackupId(null);
        sessionStorage.removeItem('socrates_selected_backup');
      })
      .finally(() => setIsLoadingAuth(false));
  }, []);

  const handleLogin = () => {
    api.getLoginUrl().then(res => res.url && (window.location.href = res.url)).catch(console.error);
  };

  const handleDevLogin = () => {
    if (!(import.meta.env.DEV && import.meta.env.VITE_ENABLE_DEV_LOGIN === 'true')) {
      return;
    }
    setIsLoadingAuth(true);
    api
      .devLogin()
      .then(res => {
        if (res && res.user) {
          setUser(res.user);
          window.location.reload();
        }
      })
      .catch(console.error)
      .finally(() => setIsLoadingAuth(false));
  };

  const handleLogout = () => {
    api
      .logout()
      .then(() => {
        setUser(null);
        setBackups([]);
        setSelectedBackupId(null);
        sessionStorage.removeItem('socrates_selected_backup');
        setCurationSummary(null);
        setBackupInfo(null);
        setMyWriter(null);
      })
      .catch(console.error);
  };

  // Map legacy TabType to new router URL paths
  const handleNavigateTab = (tab: TabType) => {
    const pathToTab: Record<TabType, string> = {
      status: '/',
      run: '/system/pipeline',
      writers: '/writers',
      characters: '/characters',
      scenes: '/scenes',
      chat_sessions: '/sessions',
      events: '/events',
      scene_issues: '/curation/issues',
      flagged_messages: '/curation/flagged',
      admin: '/system/admin',
      users: '/system/users',
      new_backup: '/backups/new',
    };
    navigate(pathToTab[tab] || '/');
  };

  // 1. Loading screen guard
  if (isLoadingAuth) {
    return (
      <div className="loading-screen">
        <div className="panel-surface login-card">
          <Loader2
            size={36}
            className="animate-spin"
            style={{ color: 'var(--accent-secondary)', marginBottom: '1.25rem' }}
          />
          <p className="banner-subtitle">Checking session...</p>
        </div>
      </div>
    );
  }

  // 3. Login gate: unauthenticated users cannot access any protected view
  if (!user) {
    return (
      <div className="login-container">
        <div className="glass-panel login-card">
          <Database
            size={56}
            style={{ color: 'var(--accent-secondary)', marginBottom: '1.5rem', opacity: 0.8 }}
          />
          <h1 className="login-title">Welcome to Socrates</h1>
          <p className="login-desc">
            Discord chatlog download, parsing, and analysis platform. Please sign in with Discord to
            access backups and curation queues.
          </p>
          <div className="flex-col items-center gap-sm">
            <button
              type="button"
              onClick={handleLogin}
              className="btn btn-primary"
            >
              <LogIn size={20} /> Log in with Discord
            </button>
            {import.meta.env.DEV && import.meta.env.VITE_ENABLE_DEV_LOGIN === 'true' && (
              <button
                type="button"
                onClick={handleDevLogin}
                className="btn btn-secondary btn-sm"
              >
                Dev Login (Localhost)
              </button>
            )}
          </div>
        </div>
      </div>
    );
  }

  // 4. Authenticated application shell with full URL routing
  const selectedBackup =
    backups.find(b => (b.id || b.backup_id) === selectedBackupId) || null;
  const effectiveRole = getEffectiveRole(user, backupInfo, selectedBackup);
  const roleLevel = getEffectiveRoleLevel(user, backupInfo, selectedBackup);
  const isInstanceAdmin = user.is_instance_admin === true;
  const canCurate = isInstanceAdmin || roleLevel >= ROLE_LEVELS.curator;
  const canManageBackup = isInstanceAdmin || roleLevel >= ROLE_LEVELS.server_admin;
  const botInGuild = backupInfo?.bot_in_guild ?? selectedBackup?.bot_in_guild ?? true;

  return (
    <AppShell
      user={user}
      backups={backups}
      selectedBackupId={selectedBackupId}
      onSelectBackup={handleSelectBackup}
      curationSummary={curationSummary}
      backupInfo={backupInfo}
      effectiveRole={effectiveRole}
      roleLevel={roleLevel}
      onLogout={handleLogout}
      onNewBackup={isInstanceAdmin ? () => navigate('/backups/new') : undefined}
    >
      {selectedBackupId && botInGuild === false && (
        <div className="banner-warning" role="status">
          <div className="banner-content">
            <AlertTriangle size={20} className="flex-shrink-0" />
            <div>
              <strong>Archived Backup</strong> — The bot is no longer in this Discord server (Instance Admin access only).
            </div>
          </div>
        </div>
      )}

      {backupInfo?.is_schema_outdated && (
        <div className="banner-danger">
          <div className="banner-content">
            <AlertTriangle size={22} className="flex-shrink-0" />
            <div>
              <strong>Database schema is outdated:</strong> Backup database is schema v
              {backupInfo.schema_version ?? 0}, but the application requires v
              {backupInfo.current_schema_version ?? 8}. Please upgrade the database.
            </div>
          </div>
          {canManageBackup && (
            <button
              type="button"
              className="btn btn-danger btn-sm"
              onClick={handleUpgradeDatabase}
              disabled={isUpgrading}
            >
              {isUpgrading && <Loader2 size={16} className="animate-spin" />}
              {isUpgrading ? 'Upgrading Database...' : 'Upgrade Database Now'}
            </button>
          )}
        </div>
      )}

      <ErrorBoundary fallbackTab={() => navigate('/')}>
        <Routes>
          <Route
            path="/"
            element={
              <RequireBackup
                backupId={selectedBackupId}
                backups={backups}
                isInstanceAdmin={isInstanceAdmin}
                onSelectBackup={handleSelectBackup}
              >
                <StatusTab
                  backupId={selectedBackupId}
                  setTab={handleNavigateTab}
                  curationSummary={curationSummary}
                  backupInfo={backupInfo}
                  backupError={backupError}
                  isLoading={isLoadingBackup}
                  roleLevel={roleLevel}
                  onUpgrade={canManageBackup ? handleUpgradeDatabase : undefined}
                  isUpgrading={isUpgrading}
                />
              </RequireBackup>
            }
          />
          <Route path="/status" element={<Navigate to="/" replace />} />
          <Route
            path="/characters"
            element={
              <RequireBackup
                backupId={selectedBackupId}
                backups={backups}
                isInstanceAdmin={isInstanceAdmin}
                onSelectBackup={handleSelectBackup}
              >
                <CharactersTab
                  backupId={selectedBackupId!}
                  backupInfo={backupInfo}
                  backupError={backupError}
                  backupLoading={isLoadingBackup}
                  currentUser={user}
                  roleLevel={roleLevel}
                  myWriter={myWriter}
                  onNavigateToWriters={() => navigate('/writers')}
                />
              </RequireBackup>
            }
          />
          <Route
            path="/writers"
            element={
              <RequireBackup
                backupId={selectedBackupId}
                backups={backups}
                isInstanceAdmin={isInstanceAdmin}
                onSelectBackup={handleSelectBackup}
              >
                <WritersTab
                  backupId={selectedBackupId!}
                  backupInfo={backupInfo}
                  backupError={backupError}
                  backupLoading={isLoadingBackup}
                  currentUser={user}
                  roleLevel={roleLevel}
                  onRefreshSummary={refreshSummary}
                />
              </RequireBackup>
            }
          />
          <Route
            path="/scenes"
            element={
              <RequireBackup
                backupId={selectedBackupId}
                backups={backups}
                isInstanceAdmin={isInstanceAdmin}
                onSelectBackup={handleSelectBackup}
              >
                <ScenesTab
                  backupId={selectedBackupId!}
                  backupInfo={backupInfo}
                  backupError={backupError}
                  backupLoading={isLoadingBackup}
                  roleLevel={roleLevel}
                  myWriter={myWriter}
                  onNavigateToWriters={() => navigate('/writers')}
                />
              </RequireBackup>
            }
          />
          <Route
            path="/sessions"
            element={
              <RequireBackup
                backupId={selectedBackupId}
                backups={backups}
                isInstanceAdmin={isInstanceAdmin}
                onSelectBackup={handleSelectBackup}
              >
                <ChatSessionsTab
                  backupId={selectedBackupId!}
                  backupInfo={backupInfo}
                  backupError={backupError}
                  backupLoading={isLoadingBackup}
                  roleLevel={roleLevel}
                  myWriter={myWriter}
                  onNavigateToWriters={() => navigate('/writers')}
                />
              </RequireBackup>
            }
          />
          <Route
            path="/events"
            element={
              <RequireBackup
                backupId={selectedBackupId}
                backups={backups}
                isInstanceAdmin={isInstanceAdmin}
                onSelectBackup={handleSelectBackup}
              >
                <EventsTab
                  backupId={selectedBackupId!}
                  backupInfo={backupInfo}
                  backupError={backupError}
                  backupLoading={isLoadingBackup}
                  roleLevel={roleLevel}
                  myWriter={myWriter}
                  onNavigateToWriters={() => navigate('/writers')}
                  onRefreshSummary={refreshSummary}
                />
              </RequireBackup>
            }
          />
          <Route
            path="/curation/issues"
            element={
              <RequireBackup
                backupId={selectedBackupId}
                backups={backups}
                isInstanceAdmin={isInstanceAdmin}
                onSelectBackup={handleSelectBackup}
              >
                {canCurate ? (
                  <SceneIssuesTab
                    backupId={selectedBackupId!}
                    backupInfo={backupInfo}
                    backupError={backupError}
                    backupLoading={isLoadingBackup}
                    roleLevel={roleLevel}
                    onRefreshSummary={refreshSummary}
                  />
                ) : (
                  <AccessDeniedState
                    title="Access Denied"
                    message="Access Denied: Curation tools require Curator or Administrator permissions."
                    onBack={() => navigate('/')}
                  />
                )}
              </RequireBackup>
            }
          />
          <Route
            path="/curation/flagged"
            element={
              <RequireBackup
                backupId={selectedBackupId}
                backups={backups}
                isInstanceAdmin={isInstanceAdmin}
                onSelectBackup={handleSelectBackup}
              >
                {canCurate ? (
                  <FlaggedMessagesTab
                    backupId={selectedBackupId!}
                    backupInfo={backupInfo}
                    backupError={backupError}
                    backupLoading={isLoadingBackup}
                    roleLevel={roleLevel}
                    onRefreshSummary={refreshSummary}
                  />
                ) : (
                  <AccessDeniedState
                    title="Access Denied"
                    message="Access Denied: Curation tools require Curator or Administrator permissions."
                    onBack={() => navigate('/')}
                  />
                )}
              </RequireBackup>
            }
          />
          <Route
            path="/system/pipeline"
            element={
              <RequireBackup
                backupId={selectedBackupId}
                backups={backups}
                isInstanceAdmin={isInstanceAdmin}
                onSelectBackup={handleSelectBackup}
              >
                {canManageBackup ? (
                  <RunTab
                    backupId={selectedBackupId!}
                    backupInfo={backupInfo}
                    user={user}
                    roleLevel={roleLevel}
                    statusPollTick={statusPollTick}
                    onPollStatus={pollBackupStatus}
                    onRefreshSummary={refreshSummary}
                    onBackupInfoChange={handleBackupInfoChange}
                  />
                ) : (
                  <AccessDeniedState
                    title="Server Admin Access Required"
                    message="You must be a Server Admin or Instance Admin to access pipeline execution and configuration."
                    onBack={() => navigate('/')}
                  />
                )}
              </RequireBackup>
            }
          />
          <Route
            path="/system/users"
            element={
              <RequireBackup
                backupId={selectedBackupId}
                backups={backups}
                isInstanceAdmin={isInstanceAdmin}
                onSelectBackup={handleSelectBackup}
              >
                {canManageBackup ? (
                  <UsersTab backupId={selectedBackupId!} onRefreshSummary={refreshSummary} />
                ) : (
                  <AccessDeniedState
                    title="Server Admin Access Required"
                    message="You must be a Server Admin or Instance Admin to manage Discord role mappings and user restrictions."
                    onBack={() => navigate('/')}
                  />
                )}
              </RequireBackup>
            }
          />
          <Route
            path="/system/admin"
            element={
              isInstanceAdmin ? (
                <AdminTab onRefreshSummary={refreshSummary} />
              ) : (
                <AccessDeniedState
                  title="Administrator Access Required"
                  message="You must be an administrator to access system admin operations and global logs."
                  onBack={() => navigate('/')}
                />
              )
            }
          />
          <Route
            path="/backups/new"
            element={
              isInstanceAdmin ? (
                <NewBackupTab
                  user={user}
                  existingBackups={backups}
                  onStart={async (newBackupId?: string) => {
                    try {
                      const data = await api.getBackups();
                      if (Array.isArray(data)) {
                        setBackups(data);
                        const targetId =
                          newBackupId ||
                          (data.length > 0
                            ? data[data.length - 1].id || data[data.length - 1].backup_id || ''
                            : '');
                        if (targetId) {
                          handleSelectBackup(targetId);
                        }
                      }
                    } catch (err) {
                      console.error(err);
                    }
                    navigate('/system/pipeline');
                  }}
                  onCancel={() => navigate('/')}
                />
              ) : (
                <AccessDeniedState
                  title="Administrator Access Required"
                  message="Only Instance Administrators can create new backups."
                  onBack={() => navigate('/')}
                />
              )
            }
          />
          <Route path="*" element={<Navigate to="/" replace />} />
        </Routes>
      </ErrorBoundary>
    </AppShell>
  );
}

export default function App() {
  return (
    <BrowserRouter>
      <Routes>
        <Route path="/auth/callback" element={<AuthCallback />} />
        <Route path="/*" element={<AppContent />} />
      </Routes>
    </BrowserRouter>
  );
}
