import { AlertTriangle } from 'lucide-react';

interface AccessDeniedStateProps {
  title: string;
  message: string;
  onBack: () => void;
}

export function AccessDeniedState({ title, message, onBack }: AccessDeniedStateProps) {
  return (
    <div className="empty-state" role="alert">
      <AlertTriangle
        size={48}
        className="empty-state-icon"
        style={{ color: 'var(--warning)' }}
      />
      <h3 className="empty-state-title">{title}</h3>
      <p className="empty-state-desc">{message}</p>
      <button type="button" className="btn btn-secondary" onClick={onBack}>
        Return to Status
      </button>
    </div>
  );
}
