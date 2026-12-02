import React, { useState } from 'react';
import { AlertTriangle, Archive } from 'lucide-react';
import { Modal, Button } from '@/components/ui';
import { api, getErrorMessage } from '@/api';
import type { ArchiveBackupResponse } from '@/types';

export interface ArchiveBackupModalProps {
  backupId: string;
  backupName: string;
  currentMode: 'backupless' | 'full';
  onClose: () => void;
  onArchived: (res: ArchiveBackupResponse) => void;
}

export const ArchiveBackupModal: React.FC<ArchiveBackupModalProps> = ({
  backupId,
  backupName,
  currentMode,
  onClose,
  onArchived,
}) => {
  const [finalSync, setFinalSync] = useState(false);
  const [downloadJsons, setDownloadJsons] = useState(true);
  const [archiving, setArchiving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const handleConfirm = async () => {
    if (archiving) return;
    setArchiving(true);
    setError(null);
    try {
      const res =
        currentMode === 'full'
          ? await api.archiveBackup(backupId, { download_jsons: false, final_sync: finalSync })
          : await api.archiveBackup(backupId, { download_jsons: downloadJsons, final_sync: false });
      onArchived(res);
    } catch (err) {
      setError(getErrorMessage(err, 'Failed to archive Codex.'));
      setArchiving(false);
    }
  };

  const modalTitle = (
    <div className="flex-row items-center gap-xs">
      <Archive size={18} style={{ color: 'var(--warning)' }} />
      <span>Archive Codex: {backupName}</span>
    </div>
  );

  const confirmLabel =
    currentMode === 'full'
      ? finalSync
        ? 'Run Final Sync & Archive Codex'
        : 'Archive Codex'
      : downloadJsons
      ? 'Download JSONs & Archive Codex'
      : 'Freeze Skeleton-Only Now';

  const footer = (
    <div className="flex-row items-center justify-end gap-sm w-full">
      <Button variant="ghost" size="sm" onClick={onClose} disabled={archiving}>
        Cancel
      </Button>
      <Button
        variant="warning"
        size="sm"
        onClick={handleConfirm}
        loading={archiving}
        disabled={archiving}
        icon={<Archive size={14} />}
      >
        {confirmLabel}
      </Button>
    </div>
  );

  return (
    <Modal
      isOpen={true}
      onClose={() => {
        if (!archiving) onClose();
      }}
      title={modalTitle}
      size="md"
      footer={footer}
      closeOnBackdropClick={!archiving}
    >
      <div className="flex-col gap-md">
        {error && (
          <div className="banner-danger mb-0">
            <span className="text-md">{error}</span>
          </div>
        )}

        <div className="banner-warning mb-0 flex-col items-start gap-xs" role="alert">
          <div className="flex-row items-center gap-xs" style={{ fontWeight: 600, fontSize: '0.875rem' }}>
            <AlertTriangle size={16} style={{ flexShrink: 0 }} />
            <span>One-Way Conversion to Offline Mode</span>
          </div>
          <p style={{ margin: 0, fontSize: '0.825rem', lineHeight: 1.5 }}>
            Archiving sets <code>storageMode</code> permanently to <strong>Offline / Archived</strong> and
            freezes all future Discord syncs. This cannot be reversed on this Codex (though you can
            later import its characters, writers, and curation into a new live Codex).
          </p>
        </div>

        {currentMode === 'full' ? (
          <div
            className="flex-col gap-xs"
            style={{
              padding: '0.85rem 1rem',
              background: 'var(--bg-tertiary)',
              border: '1px solid var(--border-color)',
              borderRadius: 'var(--radius-sm)',
            }}
          >
            <label
              style={{
                display: 'flex',
                alignItems: 'center',
                gap: '0.5rem',
                cursor: archiving ? 'not-allowed' : 'pointer',
                fontSize: '0.9rem',
                fontWeight: 600,
                color: 'var(--text-primary)',
              }}
            >
              <input
                type="checkbox"
                checked={finalSync}
                disabled={archiving}
                onChange={e => setFinalSync(e.target.checked)}
              />
              <span>Run final Sync Updates before archiving</span>
            </label>
            <p className="text-muted m-0" style={{ fontSize: '0.8rem', lineHeight: 1.45, paddingLeft: '1.4rem' }}>
              {finalSync
                ? 'Runs one last incremental Discord sync first, then transitions automatically to Offline mode when finished.'
                : 'Locks this Codex immediately to Offline mode using the existing raw Discord message backup Data/*.json files and SQLite databases.'}
            </p>
          </div>
        ) : (
          <div className="flex-col gap-sm">
            <label
              style={{
                display: 'flex',
                alignItems: 'flex-start',
                gap: '0.55rem',
                padding: '0.8rem 0.95rem',
                background: downloadJsons ? 'var(--accent-faint)' : 'var(--bg-tertiary)',
                border: `1px solid ${downloadJsons ? 'var(--accent-border)' : 'var(--border-color)'}`,
                borderRadius: 'var(--radius-sm)',
                cursor: archiving ? 'not-allowed' : 'pointer',
              }}
            >
              <input
                type="radio"
                name={`archiveBackuplessOption_${backupId}`}
                checked={downloadJsons}
                disabled={archiving}
                onChange={() => setDownloadJsons(true)}
                style={{ marginTop: '0.2rem' }}
              />
              <div className="flex-col gap-xs">
                <strong style={{ fontSize: '0.875rem', color: 'var(--text-primary)' }}>
                  Download JSONs &amp; Archive Codex (Recommended while server is live)
                </strong>
                <span className="text-secondary" style={{ fontSize: '0.8rem', lineHeight: 1.45 }}>
                  Downloads raw Discord message backup <code>Data/*.json</code> histories for all
                  non-deleted channels (both selected and unselected), preserves already-deleted
                  channels as skeleton-only, and switches to Offline mode once complete.
                </span>
              </div>
            </label>

            <label
              style={{
                display: 'flex',
                alignItems: 'flex-start',
                gap: '0.55rem',
                padding: '0.8rem 0.95rem',
                background: !downloadJsons ? 'var(--warning-subtle)' : 'var(--bg-tertiary)',
                border: `1px solid ${!downloadJsons ? 'var(--warning-border)' : 'var(--border-color)'}`,
                borderRadius: 'var(--radius-sm)',
                cursor: archiving ? 'not-allowed' : 'pointer',
              }}
            >
              <input
                type="radio"
                name={`archiveBackuplessOption_${backupId}`}
                checked={!downloadJsons}
                disabled={archiving}
                onChange={() => setDownloadJsons(false)}
                style={{ marginTop: '0.2rem' }}
              />
              <div className="flex-col gap-xs">
                <strong style={{ fontSize: '0.875rem', color: 'var(--text-primary)' }}>
                  Freeze Skeleton-Only Now (Server deleted/unavailable)
                </strong>
                <span className="text-secondary" style={{ fontSize: '0.8rem', lineHeight: 1.45 }}>
                  Immediately freezes this Codex into Offline mode with zero Discord API calls.
                  Existing skeletons and curation stay intact, while <code>Rescan Local JSONs</code>{' '}
                  remains unavailable.
                </span>
              </div>
            </label>
          </div>
        )}
      </div>
    </Modal>
  );
};
