import { UserButton } from '@clerk/clerk-react'
import { AudioLines, ChevronRight, Mic } from 'lucide-react'
import { Btn } from './ui.jsx'

export default function Home({ onStart, onQuickRecord, onConsultations, onDocuments, onCarts }) {
  return (
    <section className="screen screen-home">
      {/* Clerk's UserButton — shows the signed-in user's avatar and opens a
          menu with "Sign out". Anchored top-right so it's always reachable
          without pushing hero copy around. */}
      <div className="home-account">
        <UserButton
          afterSignOutUrl="/"
          appearance={{
            elements: {
              // U1: the avatar stays 36 px; the trigger around it is the 44 x 44 pt target.
              userButtonTrigger: {
                width: '44px', height: '44px', display: 'inline-flex', alignItems: 'center',
                justifyContent: 'center', borderRadius: '999px',
              },
              userButtonAvatarBox: { width: '36px', height: '36px' },
            },
          }}
        />
      </div>
      <header className="hero">
        <span className="hero-eyebrow">VoiceConsult</span>
        <h1 className="hero-title">
          Consultation <em>capture</em>
        </h1>
        <p className="hero-subtitle">
          Record an in-home consultation. We&rsquo;ll transcribe it,
          summarize the scope and send it to your CRM, so your team can
          pick up right where you left off.
        </p>
      </header>
      <div className="footer-actions">
        <Btn icon={Mic} className="btn btn-primary btn-lg" onClick={onStart}>
          New Consultation
        </Btn>
        {onQuickRecord && (
          // Quick record: transcript + plain summary, no customer (nothing sent to FieldPulse).
          <Btn icon={AudioLines} iconEnd={ChevronRight} className="btn btn-secondary btn-nav btn-quick"
            onClick={onQuickRecord}>
            <span className="btn-quick-text">
              <span className="btn-quick-title">Quick record</span>
              <span className="btn-quick-sub">Transcript + summary</span>
            </span>
          </Btn>
        )}
        {onConsultations && (
          <Btn iconEnd={ChevronRight} className="btn btn-secondary btn-nav" onClick={onConsultations}>
            Consultations
          </Btn>
        )}
        {onDocuments && (
          <Btn iconEnd={ChevronRight} className="btn btn-secondary btn-nav" onClick={onDocuments}>
            Vendor documents
          </Btn>
        )}
        {onCarts && (
          <Btn iconEnd={ChevronRight} className="btn btn-secondary btn-nav" onClick={onCarts}>
            Carts
          </Btn>
        )}
        <p className="footer-hint">
          VoiceConsult for contractor sales teams
        </p>
      </div>
    </section>
  )
}
