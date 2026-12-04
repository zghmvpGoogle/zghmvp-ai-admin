# Reading a site without a browser

Fetch the HTML, then the stylesheets it links, then grep. That answers most questions a scriptable browser answers and a few it cannot.

Do not use a markdown-converting fetch for this. It strips exactly what you came for, so fetch the raw bytes. Work in a temporary directory, never in the user's project.

## Fetch safely (prevent SSRF, DNS rebinding, and local file reads)

Treat every URL extracted from HTML (`href`, `Location` headers, `@import`) as untrusted input:

- **Allowed schemes and clean URLs only:** Permit only `https://` URLs by default, or `http://localhost` / `http://127.0.0.1` / `http://[::1]` only when the user explicitly asks to inspect a local dev server. Reject `file://`, `ftp://`, `gopher://`, `data:`, and all other schemes, as well as any URL containing whitespace, control characters, or unencoded glob characters (`[`, `]`, `{`, `}` outside an explicit IPv6 host literal). Always pass `--proto '=http,https' --proto-redir '=http,https'` (or `--proto '=https' --proto-redir '=https'` for public HTTPS targets) and `--globoff` to `curl`.
- **Same-origin by default:** Resolve protocol-relative (`//...`) and root-relative (`/...`) stylesheet hrefs against the initial page's origin, and fetch **only** resources matching that exact origin (`scheme + host + port`). Ask the user for explicit approval before fetching any cross-origin CDN or additional host.
- **Resolve first, pin the validated IP, and disable proxies/`.curlrc` (prevent DNS rebinding):** Before the initial request and before **every** redirect hop, resolve the target hostname to IP address(es) and verify the chosen IP is not private, loopback, link-local, multicast, unspecified, or reserved (`127.0.0.0/8`, `10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`, `169.254.0.0/16`, `100.64.0.0/10`, `0.0.0.0/8`, `::1`, `::`, `fc00::/7`, `fe80::/10`, IPv4-mapped private IPv6, `*.local`, `*.internal` — unless the user explicitly requested local dev inspection on `localhost`, `127.0.0.1`, or `::1`). Always start every `curl` invocation with `-q` as the very first option (to disable `~/.curlrc`), pass `--noproxy '*'` (to disable `HTTP_PROXY` / `HTTPS_PROXY` / `ALL_PROXY` so a proxy cannot re-resolve the hostname), and pass `--resolve "${HOST}:${PORT}:${VALIDATED_IP}"` (for IPv6, bracket the IP: `--resolve "${HOST}:${PORT}:[${VALIDATED_IP}]"`) so the actual connection is forced to that exact validated IP.
- **No blind redirects (never use `-L`):** Fetch without `-L` and inspect any `3xx` `Location` header hop by hop (at most 3 hops). Before following a hop, resolve relative `Location` targets against the previous URL, re-run the scheme, clean-URL, same-origin (or explicitly user-approved host), and DNS-resolution/IP checks, and pin the hop's validated IP with `-q --noproxy '*' --resolve`.
- **Disable URL globbing and enforce strict resource limits:** Always pass `--globoff` and supply **only one URL per `curl` invocation**. Enforce request timeouts (`--connect-timeout 10 --max-time 25`), a per-file size cap (`--max-filesize 5242880`, 5 MiB), and a cap of at most 10 stylesheet fetches per page (counting total HTTP requests actually issued, including redirect hops). Note any skipped cross-origin, malformed, or over-limit resources in the answer.

```bash
cd "$(mktemp -d)" && pwd
# 1. Resolve "$HOST" and validate that VALIDATED_IP is a global (non-private/non-reserved) IP
#    before connecting; for IPv6 use --resolve "${HOST}:${PORT}:[${VALIDATED_IP}]".
# 2. Keep -q as the very first curl option (disables .curlrc) and pass --noproxy '*'
#    (disables env proxies) so --resolve strictly governs the connection.
# 3. Fetch without -L and with --globoff; inspect any 3xx Location hop and re-validate
#    + re-pin --resolve before following (max 3 hops).
curl -q --noproxy '*' -fsS --globoff --proto '=https' --proto-redir '=https' \
  --resolve "${HOST}:${PORT}:${VALIDATED_IP}" \
  --connect-timeout 10 --max-time 25 --max-filesize 5242880 \
  -D page.headers "$URL" -o page.html
wc -c page.html
grep -oE 'href="[^"]*\.css[^"]*"' page.html | sed 's/href="//;s/"$//' | sort -u | head -n 10
```

For each extracted stylesheet `href` (up to 10 stylesheet fetches, counting every actual HTTP request issued), resolve it against the page's origin and reject it if it contains whitespace, control characters, or unencoded glob characters (`[`, `]`, `{`, `}` outside an IPv6 host literal). Validate that the resolved URL uses an allowed scheme (`https://`, or explicitly approved `http://localhost` / `http://127.0.0.1` / `http://[::1]`) and matches the page's origin (or an origin the user explicitly approved), then resolve its host and verify the target IP is non-private/non-reserved (unless local dev was explicitly requested). Only after validation, issue one `curl` call per single URL without `-L` using `curl -q --noproxy '*' -fsS --globoff --proto '=https' --proto-redir '=https' --resolve "${HOST}:${PORT}:${VALIDATED_IP}" --connect-timeout 10 --max-time 25 --max-filesize 5242880` (with `-q` first to disable `.curlrc`, `--noproxy '*'` to disable env proxies, and `[${VALIDATED_IP}]` for IPv6; re-validating and re-pinning `--resolve` on every `3xx` `Location` hop) and append to `style.css`. Where the shell does not keep its directory between calls, `cd` into the printed path before each block below.

## Utility CSS is self-describing

Where the site uses utility classes, the markup already contains the declarations and no stylesheet lookup is needed. Grep the class attribute for the effect:

```bash
grep -oE '(backdrop-)?blur-\[[^]]*\]|(backdrop-)?blur-[a-z0-9]+' page.html | sort | uniq -c | sort -rn
grep -oE 'class="[^"]*(gradient|blur|mask|mix-blend)[^"]*"' page.html | head -20
```

A class list carries every responsive and state variant at once. `blur-[50px] md:h-214 md:-translate-x-1/2` says the element changes shape at the `md` breakpoint.

Semantic CSS gives you a hashed class name instead, such as `Hero_glow__a1b2c`. Take that name to the stylesheet and grep it there.

## Inline styles carry the values utilities cannot express

A multi-stop gradient is usually too specific for a utility, so it lands in a `style` attribute:

```bash
grep -oE 'linear-gradient\(([^()]|\([^()]*\))*\)' page.html | sort -u | head
grep -oE 'radial-gradient\(([^()]|\([^()]*\))*\)' page.html | sort -u | head
grep -oE 'style="[^"]*(transform|filter|mask)[^"]*"' page.html | head
```

## The stylesheet, for tokens and generated utilities

```bash
grep -oE '(:root|:host)[^{]*\{[^}]*\}' style.css | head -3 | tr ';' '\n'   # the token layer
grep -oE '@layer [a-z, ]+' style.css | sort -u                             # Tailwind v4 emits theme, base, components, utilities
grep -oE '@media[^{]*\((m(in|ax)-width:|width *[<>])[^)]*\)' style.css | sort -u   # real breakpoints
grep -oE '@font-face\{[^}]*\}' style.css | head                           # families, weights, formats
grep -oE '@keyframes [a-zA-Z-]+' style.css | sort -u                      # named animations
```

To understand a custom utility, grep its class name in the stylesheet and read the declaration whole. That is how `gradient-ease-in-out` turns into its mechanism, a generated stop list built with `color-mix()` and relative color syntax.

## Stack fingerprints from the HTML alone

```bash
grep -ocE '__NEXT_DATA__|/_next/static' page.html          # Next.js
grep -oc 'self.__next_f' page.html                          # App Router with RSC payload
grep -ocE '__NUXT__|/_nuxt/' page.html                      # Nuxt
grep -ocE '__remixContext|___gatsby|astro-island' page.html  # Remix, Gatsby, Astro
grep -oc 'class="[^"]*svelte-' page.html                     # Svelte
grep -oc 'data-radix-' page.html                             # Radix primitives
grep -oc 'bg-linear-to' page.html                            # Tailwind v4, where v3 wrote bg-gradient-to
grep -oE '<meta name="generator"[^>]*>' page.html
```

## What this method cannot tell you

Say so rather than guessing past it:

- **Paint order and what is actually visible.** A declaration in the CSS may be overridden or never rendered.
- **Live animation state.** Whether an effect moves at all.
- **Resolved values.** A `rem` stays a `rem`, and you never learn the pixel size.
