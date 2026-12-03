import { ArrowLeft } from 'lucide-react'

// C1 (2026-12-02): the one place screens get icons from. Icons are Lucide (lucide-react, ISC),
// imported by name so the build keeps only the ones used. Every icon is decorative: aria-hidden,
// never focusable, sized in em so it follows the text; the visible text (or the aria-label of an
// icon-only button) is what assistive tech reads.

// <Icon icon={Trash2} />
export function Icon({ icon: Glyph, className = '' }) {
  if (!Glyph) return null
  return (
    <Glyph aria-hidden="true" focusable="false" strokeWidth={2.25}
      className={className ? `icon ${className}` : 'icon'} />
  )
}

// A button with an icon before its visible label (`iconEnd`: one after it, e.g. a chevron on a button
// that opens another screen). Everything else (className, disabled, onClick, aria-*) is passed through
// unchanged, so swapping <button> for <Btn icon={X}> changes nothing else.
export function Btn({ icon, iconEnd, children, className = 'btn', ...rest }) {
  return (
    <button className={className} {...rest}>
      {icon ? <Icon icon={icon} /> : null}
      {children}
      {iconEnd ? <Icon icon={iconEnd} className="icon-end" /> : null}
    </button>
  )
}

// An icon-only button. `label` is required: it becomes the aria-label. CSS keeps it 44 x 44.
export function IconButton({ icon, label, className = '', ...rest }) {
  return (
    <button aria-label={label} className={className ? `icon-btn ${className}` : 'icon-btn'} {...rest}>
      <Icon icon={icon} />
    </button>
  )
}

// The white Back button in every screen's gradient header.
export function BackButton({ onClick, disabled }) {
  return <IconButton icon={ArrowLeft} label="Back" className="topbar-back" onClick={onClick} disabled={disabled} />
}

// C1b: a card that folds, like "Details for troubleshooting". A native <details> (keyboard + screen
// readers for free), OPEN by default. The summary row holds the title + status badge only: buttons are
// never put inside a <summary> (nested interactive content); `actions` sit right under it, first thing
// in the body. React sets `open` only from `defaultOpen`, so re-renders (polling) keep the user's choice.
export function Section({ title, badge = null, actions = null, defaultOpen = true, className = '', children }) {
  return (
    <details className={className ? `admin-card fold-card ${className}` : 'admin-card fold-card'} open={defaultOpen}>
      <summary className="fold-summary">
        <h3 className="admin-card-title fold-title">{title}{badge}</h3>
      </summary>
      {actions ? <div className="card-actions fold-actions">{actions}</div> : null}
      {children}
    </details>
  )
}
