# Design System: Code Review LLM Console

## Product Domain & Visual Direction
- **Domain:** Engineering quality telemetry, PR static/LLM audit funnel, and webhook job orchestration.
- **Visual Language:** High-contrast light operational notebook (`#f8fafc` canvas, `#ffffff` surface cards, `#cbd5e1` crisp 1px hairlines, `#1e3a8a` deep-navy primary action accent).
- **Typography:** System UI stack for prose/labels and native monospace (`ui-monospace`) for commit SHAs, file paths, rule codes, and evidence snippets. Every metric, line range, latency, token count, and timestamp uses `.num` (`font-variant-numeric: tabular-nums`).

## Palette & Contrast (WCAG AA / AAA)
- Canvas: `--bg-canvas: #f8fafc`
- Elevated Surface: `--bg-surface: #ffffff`
- Inset Surface: `--bg-inset: #f1f5f9`
- Primary Ink: `--ink-primary: #0f172a` (17.9:1 on `#ffffff`)
- Secondary Ink: `--ink-secondary: #334155` (10.7:1 on `#ffffff`)
- Muted Ink: `--ink-muted: #475569` (7.1:1 on `#ffffff`, WCAG AAA)
- Accent Primary: `--accent-primary: #1e3a8a` (10.3:1 with `#ffffff` label)
- Semantic Status Pairs:
  - Danger: `--danger-bg: #fef2f2`, `--danger-border: #fca5a5`, `--danger-ink: #7f1d1d`
  - Warning: `--warn-bg: #fffbeb`, `--warn-border: #fcd34d`, `--warn-ink: #78350f`
  - Success: `--success-bg: #f0fdf4`, `--success-border: #86efac`, `--success-ink: #14532d`
  - Neutral: `--neutral-bg: #f1f5f9`, `--neutral-border: #cbd5e1`, `--neutral-ink: #1e293b`

## Structural & Interaction Rules
1. **Flat Hierarchy:** Panels sit directly on `#f8fafc`; never nest cards inside cards.
2. **No Decorative Slop:** No multi-hue gradients, no decorative icon boxes above headings, no synthetic illustrations.
3. **Strict CSP Compatibility:** Zero inline `<script>` tags and zero inline `style=""` attributes; progress meters use semantic `<progress value="..." max="100">` elements styled solely in CSS.
4. **Accessible Controls:** All buttons, inputs, selects, and nav links maintain `min-height: 44px` and explicit `:focus-visible` outlines (`2px solid #1d4ed8`).
5. **Responsive & Motion:** Full support for `1440px` desktop and `390px` mobile viewports with zero horizontal overflow (`scrollWidth <= innerWidth`), plus `@media (prefers-reduced-motion: reduce)` disabling transitions and press transforms.
