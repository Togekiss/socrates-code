import { useEffect, useState } from 'react';
import { Loader2 } from 'lucide-react';
import { api } from '@/api';
import { BackupForm } from '@/features/backup/BackupForm';
import type { BackupInfo, GlobalConfig, User } from '@/types';

interface NewBackupTabProps {
  user: User;
  existingBackups: BackupInfo[];
  onStart: (newBackupId?: string) => void;
  onCancel: () => void;
}

export function NewBackupTab({
  user,
  existingBackups,
  onStart,
  onCancel,
}: NewBackupTabProps) {
  const [globalConfig, setGlobalConfig] = useState<GlobalConfig | null>(null);
  const [selectedServer, setSelectedServer] = useState<string>('');

  useEffect(() => {
    api.getGlobalConfig().then(setGlobalConfig).catch(console.error);
  }, []);

  if (!globalConfig) {
    return (
      <div className="panel-surface login-card" style={{ margin: '2rem auto' }}>
        <Loader2
          size={36}
          className="animate-spin"
          style={{ color: 'var(--accent-secondary)', marginBottom: '1.25rem' }}
        />
        <p className="banner-subtitle">Loading configuration...</p>
      </div>
    );
  }

  // Deduplicate user.authorized_guilds by s.id to prevent duplicate React keys
  const servers = Array.from(
    new Map((user?.authorized_guilds || []).map(g => [String(g.id), g])).values()
  );

  const serverInfo = servers.find(s => s.id === selectedServer);
  const sameServerBackups = selectedServer
    ? existingBackups.filter(b => String(b.server_id || '') === String(selectedServer))
    : [];
  const initialConfigForServer =
    selectedServer && serverInfo
      ? {
          ...globalConfig,
          admin: {
            ...((globalConfig.admin as Record<string, unknown>) || {}),
            serverId: serverInfo.id,
            serverName: serverInfo.name,
            backupName: serverInfo.name,
            path: '',
            categoriesToKeep: [],
            categoriesToIgnore: [],
            chatroomCategories: [],
            eventCategories: [],
            dmCategories: [],
          },
        }
      : globalConfig;

  return (
    <div className="flex-col gap-lg">
      <div className="glass-panel">
        <h2 style={{ marginTop: 0, color: 'var(--text-primary)', marginBottom: '1.5rem' }}>
          Create a New Backup
        </h2>
        <div style={{ marginBottom: '1.5rem' }}>
          <label
            htmlFor="new-backup-server-select"
            style={{
              display: 'block',
              marginBottom: '0.5rem',
              color: 'var(--text-secondary)',
              fontSize: '0.9rem',
            }}
          >
            Select a Server to Backup
          </label>
          <select
            id="new-backup-server-select"
            name="new_backup_server"
            className="select"
            value={selectedServer}
            onChange={e => setSelectedServer(e.target.value)}
          >
            <option value="">-- Select a Server --</option>
            {servers.map(s => (
              <option key={s.id} value={s.id}>
                {s.name}
              </option>
            ))}
          </select>
        </div>

        {selectedServer && (
          <div style={{ marginTop: '1rem' }}>
            <BackupForm
              key={selectedServer}
              backupId="New Backup"
              initialConfig={initialConfigForServer}
              globalConfig={globalConfig}
              sameServerBackups={sameServerBackups}
              onStart={onStart}
              onCancel={onCancel}
            />
          </div>
        )}
      </div>
    </div>
  );
}
