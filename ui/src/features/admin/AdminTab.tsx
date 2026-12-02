import { useCallback, useEffect, useRef, useState } from 'react';
import { api } from '@/api';
import {
  RotateCcw,
  Database,
  Play,
  CheckCircle,
  XCircle,
  FlaskConical,
  Loader2,
} from 'lucide-react';
import { PanelSurface, Button, LogConsole } from '@/components/ui';
import { AuditLogViewer } from '@/components/shared/AuditLogViewer';
import type { AdminTestActionResponse, GlobalConfig } from '@/types';

interface AdminTabProps {
  onRefreshSummary?: () => void;
}

export const AdminTab = ({ onRefreshSummary }: AdminTabProps) => {
  const [globalConfig, setGlobalConfig] = useState<GlobalConfig | null>(null);
  const [logs, setLogs] = useState<string[]>([]);
  const [loadingLogs, setLoadingLogs] = useState(false);

  const [activeTestAction, setActiveTestAction] = useState<'reset' | 'seed' | 'suite' | 'upgrade-all' | null>(null);
  const [testResult, setTestResult] = useState<AdminTestActionResponse | null>(null);
  const pollTimerRef = useRef<number | null>(null);
  const isMountedRef = useRef(true);

  const stopPollingSuite = useCallback(() => {
    if (pollTimerRef.current !== null) {
      window.clearInterval(pollTimerRef.current);
      pollTimerRef.current = null;
    }
  }, []);

  const fetchLogs = useCallback(() => {
    setLoadingLogs(true);
    api.getGlobalLogs(100)
      .then(res => setLogs(res.logs || []))
      .catch(console.error)
      .finally(() => setLoadingLogs(false));
  }, []);

  const startPollingSuite = useCallback(() => {
    stopPollingSuite();
    pollTimerRef.current = window.setInterval(async () => {
      try {
        const statusRes = await api.getPythonTestsStatus();
        if (!isMountedRef.current) return;
        setTestResult(statusRes);
        if (statusRes.status !== 'running') {
          stopPollingSuite();
          setActiveTestAction(null);
          fetchLogs();
          onRefreshSummary?.();
        }
      } catch (err) {
        if (!isMountedRef.current) return;
        stopPollingSuite();
        setActiveTestAction(null);
        setTestResult({
          status: 'failed',
          message: err instanceof Error ? err.message : 'Failed to poll test suite status',
        });
      }
    }, 2000);
  }, [fetchLogs, onRefreshSummary, stopPollingSuite]);

  const fetchConfig = () => {
    api.getGlobalConfig().then(res => setGlobalConfig(res)).catch(console.error);
  };

  useEffect(() => {
    isMountedRef.current = true;
    fetchLogs();
    fetchConfig();
    api.getPythonTestsStatus()
      .then(res => {
        if (!isMountedRef.current) return;
        if (res.status === 'running') {
          setActiveTestAction('suite');
          setTestResult(res);
          startPollingSuite();
        } else if (res.status !== 'idle' && res.message) {
          setTestResult(res);
        }
      })
      .catch(() => {
        // Non-fatal on initial mount
      });
    return () => {
      isMountedRef.current = false;
      stopPollingSuite();
    };
  }, [fetchLogs, startPollingSuite, stopPollingSuite]);

  const clearLogs = () => {
    api.clearGlobalLogs().then(() => setLogs([])).catch(console.error);
  };

  const updateVerbosity = (key: string, value: boolean) => {
    if (!globalConfig || !globalConfig.admin) return;
    const newConfig: GlobalConfig = {
      ...globalConfig,
      admin: {
        ...globalConfig.admin,
        verbosity: {
          ...globalConfig.admin.verbosity,
          [key]: value,
        },
      },
    };
    setGlobalConfig(newConfig);
    api.updateGlobalConfig(newConfig).catch(console.error);
  };

  const handleTestAction = async (action: 'reset' | 'seed' | 'suite' | 'upgrade-all') => {
    if (activeTestAction) return;
    setActiveTestAction(action);
    setTestResult(null);

    if (action === 'suite') {
      try {
        const res = await api.runPythonTests();
        if (!isMountedRef.current) return;
        setTestResult(res);
        if (res.status === 'running') {
          startPollingSuite();
          return;
        }
        setActiveTestAction(null);
        fetchLogs();
        onRefreshSummary?.();
      } catch (err) {
        if (!isMountedRef.current) return;
        const errorMsg = err instanceof Error ? err.message : 'Action failed';
        setTestResult({
          status: 'failed',
          message: errorMsg,
        });
        setActiveTestAction(null);
        fetchLogs();
      }
      return;
    }

    try {
      let res: AdminTestActionResponse;
      if (action === 'reset') {
        res = await api.resetTestingBackup();
      } else if (action === 'seed') {
        res = await api.seedTestingBackup();
      } else {
        res = await api.upgradeAllDatabases();
      }
      setTestResult(res);
    } catch (err) {
      const errorMsg = err instanceof Error ? err.message : 'Action failed';
      setTestResult({
        status: 'failed',
        message: errorMsg,
      });
    } finally {
      setActiveTestAction(null);
      fetchLogs();
      onRefreshSummary?.();
    }
  };

  const isTestBusy = activeTestAction !== null;

  return (
    <div className="flex-col gap-xl">
      {/* Testing & Verification Section */}
      <PanelSurface className="flex-col gap-lg">
        <div className="section-header-title-row items-center">
          <FlaskConical size={20} className="text-accent shrink-0" />
          <h2 className="section-header-title">Testing &amp; Verification</h2>
        </div>
        <p className="section-header-desc m-0">
          Manage the reversible testing dataset (<code>Elysium-sql-tests</code>) and run the fast DB &amp; security smoke suites (<code>test_db_*.py</code>, <code>test_security_*.py</code>).
        </p>

        <div className="flex-row items-center gap-sm flex-wrap">
          <Button
            variant="secondary"
            size="sm"
            onClick={() => handleTestAction('reset')}
            disabled={isTestBusy}
            loading={activeTestAction === 'reset'}
            icon={<RotateCcw size={15} />}
          >
            Reset Testing Backup
          </Button>

          <Button
            variant="secondary"
            size="sm"
            onClick={() => handleTestAction('seed')}
            disabled={isTestBusy}
            loading={activeTestAction === 'seed'}
            icon={<Database size={15} />}
          >
            Seed Testing Backup
          </Button>

          <Button
            variant="secondary"
            size="sm"
            onClick={() => handleTestAction('upgrade-all')}
            disabled={isTestBusy}
            loading={activeTestAction === 'upgrade-all'}
            icon={<Database size={15} />}
          >
            Upgrade all databases
          </Button>

          <Button
            variant="primary"
            size="sm"
            onClick={() => handleTestAction('suite')}
            disabled={isTestBusy}
            loading={activeTestAction === 'suite'}
            icon={<Play size={15} />}
          >
            Run Python Test Suite
          </Button>
        </div>

        {testResult && (
          <div className="flex-col gap-sm">
            <div
              className={`banner-${
                testResult.status === 'success'
                  ? 'success'
                  : testResult.status === 'running'
                    ? 'info'
                    : 'danger'
              } mb-0`}
            >
              <div className="flex-row items-center gap-sm">
                {testResult.status === 'success' ? (
                  <CheckCircle size={18} />
                ) : testResult.status === 'running' ? (
                  <Loader2 size={18} className="animate-spin" />
                ) : (
                  <XCircle size={18} />
                )}
                <strong>{testResult.message}</strong>
              </div>
            </div>

            {testResult.output && (
              <div
                className="log-console"
                style={{
                  height: 'auto',
                  maxHeight: '300px',
                  whiteSpace: 'pre-wrap',
                }}
              >
                {testResult.output}
              </div>
            )}
          </div>
        )}
      </PanelSurface>

      {/* Activity and Logs Section */}
      <PanelSurface className="flex-col gap-lg">
        <h2 className="section-header-title">Activity and Logging Configuration</h2>

        {globalConfig && globalConfig.admin && (
          <div className="flex-row gap-xl flex-wrap">
            <div className="flex-col gap-xs">
              <span className="sidebar-group-title" style={{ padding: 0 }}>Verbosity levels</span>
              <div className="flex-col gap-xs">
                {['info', 'debug', 'console', 'log'].map(key => (
                  <label key={key} className="flex-row items-center gap-xs" style={{ cursor: 'pointer', fontSize: '0.85rem' }}>
                    <input
                      type="checkbox"
                      checked={Boolean(globalConfig.admin?.verbosity?.[key])}
                      onChange={e => updateVerbosity(key, e.target.checked)}
                    />
                    <span>Show {key} messages</span>
                  </label>
                ))}
              </div>
            </div>

            <div className="flex-col gap-xs">
              <span className="sidebar-group-title" style={{ padding: 0 }}>Other settings</span>
              <div className="flex-col gap-xs">
                <label className="flex-row items-center gap-xs" style={{ cursor: 'pointer', fontSize: '0.85rem' }}>
                  <input
                    type="checkbox"
                    checked={Boolean(globalConfig.admin?.verbosity?.debugFiles)}
                    onChange={e => updateVerbosity('debugFiles', e.target.checked)}
                  />
                  <span>Keep debug files</span>
                </label>
              </div>
            </div>
          </div>
        )}

        <LogConsole
          logs={logs}
          loading={loadingLogs}
          onRefresh={fetchLogs}
          onClear={clearLogs}
          downloadFilename="global-log.txt"
          title="Global API & Init Logs"
        />
      </PanelSurface>

      {/* Global Audit Log Section */}
      <AuditLogViewer
        title="Global Audit Log"
        description="Authentication events, InstanceAdmin actions, and cross-backup security denials (UTC)."
        fetchLogs={api.getGlobalAuditLogs}
        showBackupColumn
      />
    </div>
  );
};
