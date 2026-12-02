import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
import { ClerkProvider, SignedIn, SignedOut } from '@clerk/clerk-react'
import App from './App.jsx'
import SignInScreen from './screens/SignInScreen.jsx'
import ErrorScreen from './screens/ErrorScreen.jsx'
import { AppErrorBoundary, initSentry } from './lib/sentry.jsx'
import './index.css'

// Sentry first, so errors during the rest of boot are reported. No-op unless
// VITE_SENTRY_DSN is set at build time (see lib/sentry.jsx).
initSentry()

// Clerk publishable key is baked in at build time via Vite's env system.
// It's public (not a secret), so shipping it in the JS bundle is fine.
const CLERK_PUBLISHABLE_KEY = import.meta.env.VITE_CLERK_PUBLISHABLE_KEY

if (!CLERK_PUBLISHABLE_KEY) {
  // Fail loudly at boot instead of rendering a mysteriously blank app —
  // saves an hour of "why doesn't sign-in work" the first time someone
  // forgets to set .env.
  throw new Error(
    'Missing VITE_CLERK_PUBLISHABLE_KEY. Set it in 3day-app/.env ' +
      '(see .env.example) — grab the value from your Clerk dashboard → API Keys.',
  )
}

// Style Clerk's built-in UI to sit inside the indigo theme (C1). The values
// mirror the CSS custom properties in index.css so the sign-in card, user
// button, and any future Clerk components read as part of the same app.
const CLERK_APPEARANCE = {
  variables: {
    colorPrimary: '#4F46E5',        // --primary
    colorText: '#0F172A',           // --text
    colorTextSecondary: '#475569',  // --text-muted
    colorBackground: '#FFFFFF',     // --surface
    colorInputBackground: '#FFFFFF',
    colorInputText: '#0F172A',
    colorDanger: '#B91C1C',         // --bad-text
    borderRadius: '12px',           // --radius-md
    fontFamily:
      "-apple-system, BlinkMacSystemFont, 'SF Pro Text', 'SF Pro', 'Segoe UI', Roboto, 'Helvetica Neue', Arial, sans-serif",
  },
  elements: {
    // Kill Clerk's default drop shadow — the sign-in wrapper in App.jsx
    // supplies the framing so the card looks native inside the app shell.
    card: {
      boxShadow: '0 12px 32px rgba(15, 23, 42, 0.12)',
      borderRadius: '16px',
    },
    formButtonPrimary: {
      // --grad-primary (white text >= 5.09:1 on both stops); hover/focus/active = --grad-primary-strong.
      backgroundColor: '#4F46E5',
      backgroundImage: 'linear-gradient(135deg, #4F46E5 0%, #5B5BEA 100%)',
      textTransform: 'none',
      fontWeight: 600,
      letterSpacing: '0',
      '&:hover': { backgroundImage: 'linear-gradient(135deg, #4338CA 0%, #4F46E5 100%)' },
      '&:focus': { backgroundImage: 'linear-gradient(135deg, #4338CA 0%, #4F46E5 100%)' },
      '&:active': { backgroundImage: 'linear-gradient(135deg, #4338CA 0%, #4F46E5 100%)' },
    },
  },
}

// A render crash anywhere shows the normal error screen instead of a blank
// page. "Try again" re-mounts the app (an active job resumes from
// localStorage); "Home" also clears an #admin hash so it lands on Home.
function CrashScreen({ resetError }) {
  return (
    <div className="app">
      <ErrorScreen
        error={{
          title: 'Something went wrong',
          message: 'The app hit an unexpected problem. Your recordings and consultations are safe.',
        }}
        onRetry={resetError}
        onHome={() => {
          if (window.location.hash) {
            window.history.replaceState(null, '', window.location.pathname + window.location.search)
          }
          resetError()
        }}
      />
    </div>
  )
}

createRoot(document.getElementById('root')).render(
  <StrictMode>
    <AppErrorBoundary fallback={CrashScreen}>
    <ClerkProvider
      publishableKey={CLERK_PUBLISHABLE_KEY}
      appearance={CLERK_APPEARANCE}
    >
      {/* Gate the whole app: signed-out users see only the sign-in card,
          signed-in users get the existing app tree. App itself only mounts
          (and its localStorage-resume effect only fires) after sign-in. */}
      <SignedOut>
        <SignInScreen />
      </SignedOut>
      <SignedIn>
        <App />
      </SignedIn>
    </ClerkProvider>
    </AppErrorBoundary>
  </StrictMode>,
)
