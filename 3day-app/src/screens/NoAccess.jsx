import { useClerk } from '@clerk/clerk-react'
import { LogOut } from 'lucide-react'
import { NOT_ALLOWED_NOTE } from '../lib/api.js'
import { Btn } from './ui.jsx'

// S9: shown instead of every screen when the server's access list (ALLOWED_USER_IDS)
// refuses the signed-in user. Nothing behind it polls; Sign out returns to SignInScreen.
export default function NoAccess() {
  const { signOut } = useClerk()
  return (
    <section className="screen screen-error">
      <div className="error-card" role="alert">
        <div className="error-badge" aria-hidden>!</div>
        <h2 className="error-title">No access</h2>
        <p className="error-message">{NOT_ALLOWED_NOTE}</p>
      </div>
      <div className="footer-actions">
        <Btn icon={LogOut} className="btn btn-primary btn-lg"
          onClick={() => { signOut().catch(() => { /* Clerk shows its own state */ }) }}>
          Sign out
        </Btn>
      </div>
    </section>
  )
}
