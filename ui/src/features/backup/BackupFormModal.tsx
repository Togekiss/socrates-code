import React from 'react';
import { Archive, Database, HardDrive } from 'lucide-react';
import { Modal, Button, Badge } from '@/components/ui';
import type { StorageMode } from '@/types';

export interface BackupStorageModeModalSectionProps {
  currentMode: StorageMode;
  canArchive: boolean;
  isSyncLocked: boolean;
  onOpenArchiveModal: () => void;
}

export const BackupStorageModeModalSection: React.FC<BackupStorageModeModalSectionProps> = ({
  currentMode,
  canArchive,
  isSyncLocked,
  onOpenArchiveModal,
}) => {
  const isFull = currentMode === 'full';
  const isOffline = currentMode === 'offline';

  const modeBadgeVariant = isFull ? 'info' : isOffline ? 'neutral' : 'accent';
  const modeLabel = isFull
    ? 'Full'
    : isOffline
    ? 'Offline / Archived'
    : 'Backupless';
  const modeIcon = isFull ? (
    <HardDrive size={13} />
  ) : isOffline ? (
    <Archive size={13} />
  ) : (
    <Database size={13} />
  );

  const modeDescription = isOffline
    ? 'Frozen local/archived Codex. Discord syncing is disabled; Offline Re-index and local JSON rescans (if Data/*.json files exist) remain available.'
    : isFull
    ? 'Stores SQLite skeletons alongside raw Discord message backups in DCE-compatible Data/*.json files. Storage mode is immutable between Backupless and Full; use Archive Codex for a one-way transition to Offline mode.'
    : 'Indexes this Codex without storing raw Discord message backups (lightweight SQLite skeletons with on-demand message hydration). Storage mode is immutable between Backupless and Full; use Archive Codex for a one-way transition to Offline mode.';

  return (
    <div className="flex-col gap-sm">
      <label style={{ display: 'block', color: 'var(--text-secondary)', fontSize: '0.9rem' }}>
        Storage Mode
      </label>
      <div
        className="flex-row items-center justify-between flex-wrap gap-sm"
        style={{
          padding: '0.75rem 0.9rem',
          background: 'var(--bg-tertiary)',
          border: '1px solid var(--border-color)',
          borderRadius: 'var(--radius-sm)',
        }}
      >
        <div className="flex-col gap-xs" style={{ flex: '1 1 280px' }}>
          <div className="flex-row items-center gap-xs flex-wrap">
            <span style={{ fontSize: '0.875rem', fontWeight: 600 }}>Current mode:</span>
            <Badge variant={modeBadgeVariant}>
              {modeIcon}
              <span>{modeLabel}</span>
            </Badge>
          </div>
          <span className="text-muted" style={{ fontSize: '0.8rem', lineHeight: 1.45 }}>
            {modeDescription}
          </span>
        </div>

        {!isOffline && canArchive && (
          <Button
            type="button"
            variant="warning"
            size="sm"
            disabled={isSyncLocked}
            onClick={onOpenArchiveModal}
            icon={<Archive size={14} />}
            title={
              isSyncLocked
                ? 'Finish or cancel the current sync before archiving this Codex.'
                : 'Convert this Codex one-way into Offline / Archived mode'
            }
          >
            Archive Codex
          </Button>
        )}
      </div>
    </div>
  );
};

interface BackupFormModalProps {
  backupId: string;
  admin: Record<string, unknown>;
  isSaving: boolean;
  saveError: string | null;
  isOffline?: boolean;
  onCancel: () => void;
  handleSaveOnly: () => void;
  handleSaveAndRun: () => void;
  handleSaveAndReindex?: () => void;
  children: React.ReactNode;
}

export const BackupFormModal: React.FC<BackupFormModalProps> = ({
  backupId,
  admin,
  isSaving,
  saveError,
  isOffline = false,
  onCancel,
  handleSaveOnly,
  handleSaveAndRun,
  handleSaveAndReindex,
  children,
}) => {
  const backupTitle =
    (admin.backupName as string) || (admin.serverName as string) || backupId;
  const serverId = (admin.serverId as string) || '';

  const modalTitle = (
    <div className="flex-row items-center gap-xs flex-wrap">
      <span>Configure Codex: {backupTitle}</span>
      {serverId && (
        <span className="text-secondary" style={{ fontSize: '0.85em', fontWeight: 'normal' }}>
          ({serverId})
        </span>
      )}
    </div>
  );

  const modalFooter = (
    <div className="flex-row items-center justify-end gap-sm">
      <Button variant="ghost" onClick={onCancel} disabled={isSaving}>
        Cancel
      </Button>
      <Button
        variant={isOffline && !handleSaveAndReindex ? 'primary' : 'secondary'}
        onClick={handleSaveOnly}
        disabled={isSaving}
        loading={isSaving}
      >
        Save configuration
      </Button>
      {isOffline ? (
        handleSaveAndReindex && (
          <Button
            variant="primary"
            onClick={handleSaveAndReindex}
            loading={isSaving}
          >
            Save &amp; Re-index Offline
          </Button>
        )
      ) : (
        <Button
          variant="primary"
          onClick={handleSaveAndRun}
          loading={isSaving}
        >
          Save &amp; Update now
        </Button>
      )}
    </div>
  );

  return (
    <Modal
      isOpen={true}
      onClose={onCancel}
      title={modalTitle}
      size="lg"
      footer={modalFooter}
    >
      <div className="flex-col gap-lg">
        {saveError && (
          <div className="banner-danger">
            <span>{saveError}</span>
          </div>
        )}
        {children}
      </div>
    </Modal>
  );
};
