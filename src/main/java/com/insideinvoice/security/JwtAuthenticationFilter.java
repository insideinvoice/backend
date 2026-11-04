package com.insideinvoice.security;

import com.insideinvoice.auth.entity.PersonalAccessToken;
import com.insideinvoice.auth.service.PersonalAccessTokenService;
import jakarta.servlet.FilterChain;
import jakarta.servlet.ServletException;
import jakarta.servlet.http.Cookie;
import jakarta.servlet.http.HttpServletRequest;
import jakarta.servlet.http.HttpServletResponse;
import lombok.NonNull;
import lombok.RequiredArgsConstructor;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.security.authentication.UsernamePasswordAuthenticationToken;
import org.springframework.security.core.context.SecurityContextHolder;
import org.springframework.security.core.userdetails.UserDetails;
import org.springframework.security.web.authentication.WebAuthenticationDetailsSource;
import org.springframework.stereotype.Component;
import org.springframework.util.StringUtils;
import org.springframework.web.filter.OncePerRequestFilter;

import java.io.IOException;

@Component
@RequiredArgsConstructor
public class JwtAuthenticationFilter extends OncePerRequestFilter {

    private static final Logger log = LoggerFactory.getLogger(JwtAuthenticationFilter.class);
    private static final String PAT_PREFIX = "pat_";

    private final JwtTokenProvider jwtTokenProvider;
    private final CustomUserDetailsService customUserDetailsService;
    private final PersonalAccessTokenService personalAccessTokenService;

    @Override
    protected void doFilterInternal(@NonNull HttpServletRequest request,
                                    @NonNull HttpServletResponse response,
                                    @NonNull FilterChain filterChain)
            throws ServletException, IOException {

        if ("OPTIONS".equalsIgnoreCase(request.getMethod())) {
            filterChain.doFilter(request, response);
            return;
        }

        try {
            String bearer = extractBearer(request);

            if (StringUtils.hasText(bearer) && bearer.startsWith(PAT_PREFIX)) {
                // Personal Access Token: authenticate as the owning user. The
                // resolve also RECORDS the hit (count + who called), so pass the
                // calling client's address and User-Agent along (V52).
                //
                // UAT-002: the token's SCOPES are enforced here, before it may
                // authenticate at all. Until this check existed a read-only PAT
                // ("invoices:read") acted as a full session — it could create and
                // delete every resource and even mint new all-powerful PATs. The
                // model is "<resource>:<read|write>" (resource = first path segment
                // after /api/); safe methods need :read, unsafe ones :write, and
                // anything unmatched fails closed.
                java.util.Optional<PersonalAccessToken> maybePat =
                        personalAccessTokenService.resolve(bearer, clientIp(request), userAgent(request));
                if (maybePat.isPresent()) {
                    PersonalAccessToken pat = maybePat.get();
                    String denial = patScopeDenial(pat, request.getMethod(), request.getRequestURI());
                    if (denial != null) {
                        // Never authenticate a scope-denied token: the client gets an
                        // explicit 403 (not a confusing 401/404 from downstream).
                        log.warn("PAT {} denied on {} {} — {}",
                                pat.getTokenPrefix(), request.getMethod(), request.getRequestURI(), denial);
                        writeScopeDenied(response, denial);
                        return;
                    }
                    try {
                        UserDetails userDetails = customUserDetailsService.loadUserById(pat.getUserId());
                        UsernamePasswordAuthenticationToken authentication =
                                new UsernamePasswordAuthenticationToken(
                                        userDetails, null, userDetails.getAuthorities());
                        authentication.setDetails(new WebAuthenticationDetailsSource().buildDetails(request));
                        SecurityContextHolder.getContext().setAuthentication(authentication);
                    } catch (Exception e) {
                        log.warn("Could not authenticate PAT for user {}", pat.getUserId(), e);
                    }
                }
            } else if (StringUtils.hasText(bearer)) {
                String jwt = bearer;
                if (jwtTokenProvider.validateToken(jwt)) {
                    Long userId = jwtTokenProvider.getUserIdFromToken(jwt);
                    UserDetails userDetails = customUserDetailsService.loadUserById(userId);

                    // Session was revoked (logout bumps token_version): treat as anonymous
                    // rather than authenticating with a token the user has already ended.
                    if (userDetails instanceof UserPrincipal principal
                            && principal.getTokenVersion() != jwtTokenProvider.getTokenVersion(jwt)) {
                        log.warn("Rejected revoked JWT for user {}", userId);
                        filterChain.doFilter(request, response);
                        return;
                    }

                    UsernamePasswordAuthenticationToken authentication =
                            new UsernamePasswordAuthenticationToken(
                                    userDetails, null, userDetails.getAuthorities());
                    authentication.setDetails(new WebAuthenticationDetailsSource().buildDetails(request));

                    SecurityContextHolder.getContext().setAuthentication(authentication);
                } else {
                    // Try cookie fallback
                    Cookie[] cookies = request.getCookies();
                    if (cookies != null) {
                        for (Cookie cookie : cookies) {
                            if ("jwt".equals(cookie.getName())) {
                                String token = cookie.getValue();
                                if (jwtTokenProvider.validateToken(token)) {
                                    Long userId = jwtTokenProvider.getUserIdFromToken(token);
                                    UserDetails userDetails = customUserDetailsService.loadUserById(userId);
                                    if (userDetails instanceof UserPrincipal principal
                                            && principal.getTokenVersion() != jwtTokenProvider.getTokenVersion(token)) {
                                        log.warn("Rejected revoked JWT (cookie) for user {}", userId);
                                        filterChain.doFilter(request, response);
                                        return;
                                    }
                                    UsernamePasswordAuthenticationToken authentication =
                                            new UsernamePasswordAuthenticationToken(
                                                    userDetails, null, userDetails.getAuthorities());
                                    authentication.setDetails(new WebAuthenticationDetailsSource().buildDetails(request));
                                    SecurityContextHolder.getContext().setAuthentication(authentication);
                                    break;
                                }
                            }
                        }
                    }
                }
            }
        } catch (Exception e) {
            log.error("Could not set user authentication in security context", e);
        }

        filterChain.doFilter(request, response);
    }

    /**
     * Surfaces a PAT must never act on: purely public endpoints. The token is
     * ignored there (the call proceeds anonymously), so a client that sends its
     * PAT header globally keeps working against login/contact/share URLs.
     */
    private static boolean isAnonymousSurface(String path) {
        return path.startsWith("/api/public/")
                || path.startsWith("/api/contact")
                || path.equals("/api/email/inbound")
                || path.equals("/api/heartbeat")
                || path.startsWith("/actuator/")
                || path.startsWith("/swagger-ui")
                || path.startsWith("/v3/api-docs");
    }

    /**
     * UAT-002 scope gate. Returns {@code null} when the token may act on the
     * request, otherwise the reason it may not.
     *
     * <p>Model: scopes are {@code <resource>:<read|write>} where resource is the
     * first path segment after {@code /api/} (invoices, customers, ...). Safe
     * methods (GET/HEAD/OPTIONS) require {@code :read}, unsafe ones {@code :write}.
     * Everything not explicitly granted fails closed. Two surfaces are session-only
     * regardless of scopes: PAT management (a token must never mint new tokens —
     * that would be instant privilege escalation) and every auth flow except
     * {@code GET /api/auth/me} (read-only introspection), because a password change
     * or logout driven by an API key would take over or kill the owner's sessions.</p>
     */
    private static String patScopeDenial(PersonalAccessToken pat, String method, String path) {
        if (isAnonymousSurface(path)) {
            return null;
        }
        if (path.startsWith("/api/auth")) {
            boolean introspection = "GET".equalsIgnoreCase(method) && path.equals("/api/auth/me");
            return introspection ? null : "auth flows require a session token";
        }
        if (path.startsWith("/api/pats")) {
            return "PAT management requires a session token";
        }
        String resource = firstApiResource(path);
        if (resource == null) {
            return "no matching scope";
        }
        boolean safeMethod = "GET".equalsIgnoreCase(method)
                || "HEAD".equalsIgnoreCase(method)
                || "OPTIONS".equalsIgnoreCase(method);
        String needed = resource + (safeMethod ? ":read" : ":write");
        String scopes = pat.getScopes() == null ? "" : pat.getScopes().toLowerCase(java.util.Locale.ROOT);
        for (String granted : scopes.split(",")) {
            if (granted.trim().equals(needed)) {
                return null;
            }
        }
        return "missing scope " + needed;
    }

    /** First path segment after {@code /api/}, e.g. {@code invoices} for /api/invoices/5/share. */
    private static String firstApiResource(String path) {
        if (!path.startsWith("/api/") || path.length() <= 5) {
            return null;
        }
        String rest = path.substring(5);
        int slash = rest.indexOf('/');
        String resource = slash >= 0 ? rest.substring(0, slash) : rest;
        if (resource.isEmpty()) {
            return null;
        }
        // The resource name lands in the 403 message; keep it to a safe charset.
        return resource.replaceAll("[^a-zA-Z0-9_-]", "");
    }

    /** Explicit 403 for a scope-denied PAT, shaped like the global error handler. */
    private void writeScopeDenied(HttpServletResponse response, String reason) throws IOException {
        response.setStatus(HttpServletResponse.SC_FORBIDDEN);
        response.setHeader("WWW-Authenticate", "Bearer error=\"insufficient_scope\"");
        response.setContentType("application/json");
        response.setCharacterEncoding("UTF-8");
        String safeReason = reason.replace("\\", "").replace("\"", "");
        response.getWriter().write("{\"success\":false,\"message\":\"Token not allowed: "
                + safeReason + "\",\"timestamp\":\"" + java.time.Instant.now() + "\"}");
    }

    private String extractBearer(HttpServletRequest request) {
        String bearerToken = request.getHeader("Authorization");
        if (StringUtils.hasText(bearerToken) && bearerToken.startsWith("Bearer ")) {
            return bearerToken.substring(7);
        }
        return null;
    }

    /**
     * Calling client's address for the PAT usage record: the first hop of
     * X-Forwarded-For when the app sits behind the platform proxy (Railway /
     * nginx append the client address there), the socket address otherwise.
     */
    private static String clientIp(HttpServletRequest request) {
        String forwarded = request.getHeader("X-Forwarded-For");
        if (StringUtils.hasText(forwarded)) {
            int comma = forwarded.indexOf(',');
            return (comma > 0 ? forwarded.substring(0, comma) : forwarded).trim();
        }
        return request.getRemoteAddr();
    }

    /** User-Agent of the calling client — "which integration" for the PAT screen. */
    private static String userAgent(HttpServletRequest request) {
        String ua = request.getHeader("User-Agent");
        return ua == null ? null : ua.trim();
    }
}
