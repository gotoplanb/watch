// The Watch /ui/ theme (#75): Direction A, "Instrument" (docs/design/mockups/instrument/).
// Compiled by the Tailwind standalone CLI: `make css` (scripts/tailwind.sh); no Node in the stack.
//
// Every meaning has exactly one token, so a status, tier or severity looks
// the same on every page. Tokens resolve through CSS variables that this
// config emits (addBase), so one class list renders in dark or light:
//   <html data-theme="dark|light" data-mode="highway|race">
// Race mode is a posture, not a theme: a `race:` variant on either theme.
const plugin = require('tailwindcss/plugin');

const themes = {
  dark: {
    surface: '#0b0f14', panel: '#121821', raised: '#1a2230', line: '#263041',
    ink: '#e6ebf2', muted: '#97a3b6',
    accent: '#5cc8ff', 'accent-ink': '#04131c',
    'status-open': '#ff6b6b', 'status-ack': '#ffb547', 'status-monitoring': '#5cc8ff',
    'status-resolved': '#4ade80', 'status-noissue': '#97a3b6', 'status-review': '#c49bff',
    'tier-t1': '#8fb3ff', 'tier-t2': '#c49bff', 'tier-t3': '#ff8fd1',
    'sev-p1': '#ff5d5d', 'sev-p2': '#ff9b42', 'sev-p3': '#e8d44d', 'sev-p4': '#97a3b6',
    'actor-human': '#e6ebf2', 'actor-ai': '#b8a6ff', 'actor-system': '#97a3b6',
    'race-strong': '#ffc21a',
  },
  light: {
    surface: '#f4f6f9', panel: '#ffffff', raised: '#eaeef3', line: '#d5dbe3',
    ink: '#111827', muted: '#4b5563',
    accent: '#0b65a8', 'accent-ink': '#ffffff',
    'status-open': '#c62828', 'status-ack': '#a35200', 'status-monitoring': '#0b65a8',
    'status-resolved': '#15803d', 'status-noissue': '#4b5563', 'status-review': '#7e22ce',
    'tier-t1': '#1d4ed8', 'tier-t2': '#7e22ce', 'tier-t3': '#be185d',
    'sev-p1': '#c62828', 'sev-p2': '#c2410c', 'sev-p3': '#8a5a00', 'sev-p4': '#4b5563',
    'actor-human': '#111827', 'actor-ai': '#6d28d9', 'actor-system': '#4b5563',
    'race-strong': '#9a6700',
  },
};

const rgb = (hex) => {
  const n = parseInt(hex.slice(1), 16);
  return `${(n >> 16) & 255} ${(n >> 8) & 255} ${n & 255}`;
};
const vars = (t) =>
  Object.fromEntries(Object.entries(t).map(([k, v]) => [`--${k}`, rgb(v)]));
const c = (name) => `rgb(var(--${name}) / <alpha-value>)`;

module.exports = {
  content: ['../incidents/templates/**/*.html', '../incidents/static/incidents/*.js',
            '../incidents/templatetags/*.py', '../incidents/*.py'],
  theme: {
    // Phone-first. Breakpoints key off the viewport (never screen.*):
    // inner catches the unfolded Duo (669 portrait, 867 landscape).
    screens: { inner: '640px', desk: '1024px' },
    extend: {
      // The same breakpoints as container queries, so one partial
      // reflows inside whatever box it is rendered in.
      containers: { inner: '640px', desk: '1024px' },
      colors: {
        surface: c('surface'), panel: c('panel'), raised: c('raised'), line: c('line'),
        ink: c('ink'), muted: c('muted'),
        accent: { DEFAULT: c('accent'), ink: c('accent-ink') },
        status: {
          open: c('status-open'), ack: c('status-ack'), monitoring: c('status-monitoring'),
          resolved: c('status-resolved'), noissue: c('status-noissue'), review: c('status-review'),
        },
        tier: { t1: c('tier-t1'), t2: c('tier-t2'), t3: c('tier-t3') },
        sev: { p1: c('sev-p1'), p2: c('sev-p2'), p3: c('sev-p3'), p4: c('sev-p4') },
        // Who wrote this line of the case history?
        actor: { human: c('actor-human'), ai: c('actor-ai'), system: c('actor-system') },
        // The band is the same yellow in both themes; race-strong is the
        // readable accent for clocks and bars on that theme's surface.
        race: { DEFAULT: '#ffc21a', ink: '#1a1300', dim: '#3a2c00', strong: c('race-strong') },
      },
      fontFamily: {
        sans: ['Inter', 'ui-sans-serif', 'system-ui', 'sans-serif'],
        mono: ['"JetBrains Mono"', 'ui-monospace', 'SFMono-Regular', 'monospace'],
      },
      backgroundImage: {
        // Not color alone: race mode also carries a hazard stripe pattern.
        'race-stripes':
          'repeating-linear-gradient(135deg, #ffc21a 0 14px, #3a2c00 14px 28px)',
      },
    },
  },
  plugins: [
    require('@tailwindcss/container-queries'),
    plugin(({ addBase, addVariant }) => {
      addBase({
        ':root, [data-theme="dark"]': { ...vars(themes.dark), colorScheme: 'dark' },
        '[data-theme="light"]': { ...vars(themes.light), colorScheme: 'light' },
      });
      addVariant('race', '[data-mode="race"] &');
      addVariant('highway', '[data-mode="highway"] &');
    }),
  ],
};
