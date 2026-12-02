import { useEffect, useRef, useState } from 'react';
import { useNavigate, useSearchParams } from 'react-router-dom';
import { AlertCircle, Loader2 } from 'lucide-react';
import { api } from '@/api';

export function AuthCallback() {
  const [searchParams] = useSearchParams();
  const navigate = useNavigate();
  const [error, setError] = useState<string | null>(null);
  const hasRequested = useRef(false);

  useEffect(() => {
    const code = searchParams.get('code');
    const state = searchParams.get('state');
    if (!code) {
      setError('No authorization code provided by Discord.');
      return;
    }
    if (!state) {
      setError('Missing OAuth state parameter.');
      return;
    }
    if (hasRequested.current) return;
    hasRequested.current = true;

    api
      .authDiscord(code, state)
      .then(res => {
        if (res.status === 'success') navigate('/', { replace: true });
        else setError('Authentication failed. Please try again.');
      })
      .catch(err => {
        console.error(err);
        setError(err.message || 'Authentication failed or you are not in the required servers.');
      });
  }, [searchParams, navigate]);

  return (
    <div className="login-container">
      <div className="glass-panel login-card">
        {error ? (
          <>
            <AlertCircle size={48} className="text-danger" style={{ marginBottom: '1.25rem' }} />
            <h2 className="login-title">Authentication Failed</h2>
            <p className="login-desc">{error}</p>
            <button
              type="button"
              onClick={() => navigate('/', { replace: true })}
              className="btn btn-secondary"
            >
              Return to Home
            </button>
          </>
        ) : (
          <>
            <div style={{ display: 'inline-flex', marginBottom: '1.5rem' }}>
              <div
                style={{
                  width: '64px',
                  height: '64px',
                  borderRadius: '50%',
                  background: 'var(--accent-subtle)',
                  display: 'flex',
                  alignItems: 'center',
                  justifyContent: 'center',
                  border: '1px solid var(--border-color)',
                }}
              >
                <Loader2 size={32} className="animate-spin" style={{ color: 'var(--accent-secondary)' }} />
              </div>
            </div>
            <h2 className="login-title">Authenticating with Discord</h2>
            <p className="login-desc" style={{ marginBottom: 0 }}>
              Verifying server memberships and setting up your session...
            </p>
          </>
        )}
      </div>
    </div>
  );
}
