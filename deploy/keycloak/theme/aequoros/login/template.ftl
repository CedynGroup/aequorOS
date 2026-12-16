<#--
  AequorOS page frame for every Keycloak sign-in screen.

  It keeps keycloak.v2's registrationLayout contract (the same nested sections,
  messages, scripts and forms), so every inherited page template still works. What
  changes is the frame around them: a brand panel that matches the application the
  person is signing in to, and a sign-in column in that application's colours.

    aequoros-console   staff operator console   (dark, editorial)
    srg-portal         AequorOS Portal          (navy panel, light card)
    anything else      the bank application     (dark, editorial)
-->
<#import "field.ftl" as field>
<#import "footer.ftl" as loginFooter>
<#import "theme-resources.ftl" as themeResourceTags>

<#assign aqClientId = (client.clientId)!"">
<#if aqClientId == "srg-portal">
  <#assign aqApp = "portal">
<#elseif aqClientId == "aequoros-console">
  <#assign aqApp = "console">
<#else>
  <#assign aqApp = "bank">
</#if>
<#assign aqYear = .now?string("yyyy")>

<#macro username>
  <#assign label>
    <#if !realm.loginWithEmailAllowed>${msg("username")}<#elseif !realm.registrationEmailAsUsername>${msg("usernameOrEmail")}<#else>${msg("email")}</#if>
  </#assign>
  <@field.group name="username" label=label>
    <div class="${properties.kcInputGroup}">
      <div class="${properties.kcInputGroupItemClass} ${properties.kcFill}">
        <span class="${properties.kcInputClass} ${properties.kcFormReadOnlyClass}">
          <input id="kc-attempted-username" value="${auth.attemptedUsername}" readonly>
        </span>
      </div>
      <div class="${properties.kcInputGroupItemClass}">
        <button id="reset-login" class="${properties.kcFormPasswordVisibilityButtonClass} kc-login-tooltip" type="button"
              aria-label="${msg('restartLoginTooltip')}" onclick="location.href='${url.loginRestartFlowUrl}'">
            <i class="fa-sync-alt fas" aria-hidden="true"></i>
            <span class="kc-tooltip-text">${msg("restartLoginTooltip")}</span>
        </button>
      </div>
    </div>
  </@field.group>
</#macro>

<#-- The AequorOS wordmark, as each application draws it. -->
<#macro wordmark inverse=true>
  <#if aqApp == "portal">
    <div class="aq-portal-id">
      <img src="${url.resourcesPath}/img/mark.svg" width="48" height="48" alt="">
      <span class="aq-portal-id-text">
        <span class="aq-portal-id-name">${msg("aqPortalName")}</span>
        <span class="aq-portal-id-sub">${msg("aqPortalSubtitle")}</span>
      </span>
    </div>
  <#else>
    <div class="aq-wordmark aq-wordmark-${aqApp}<#if !inverse> aq-wordmark-plain</#if>">
      <div class="aq-wordmark-name">AequorOS</div>
      <div class="aq-wordmark-tag">${msg("aq_" + aqApp + "_tagline")}</div>
    </div>
  </#if>
</#macro>

<#-- The left-hand panel: the same statement the application's own sign-in page makes. -->
<#macro brandPanel>
  <#if aqApp == "portal">
    <aside class="aq-brand aq-brand-portal" aria-label="${msg('aqAboutThisSystem')}">
      <@wordmark />
      <div class="aq-portal-lead">
        <p class="aq-portal-headline">${msg("aqPortalHeadline")}</p>
        <p class="aq-portal-copy">${msg("aqPortalCopy")}</p>
      </div>
      <ul class="aq-portal-points">
        <#list [
          ["aqPortalPoint1", "M12 3l7 3v5c0 4.5-3 8-7 10-4-2-7-5.5-7-10V6z M9 12l2 2 4-4"],
          ["aqPortalPoint2", "M7 4h7l4 4v12H7z M14 4v4h4 M9.5 14l2 2 3.5-4"],
          ["aqPortalPoint3", "M15 4a5 5 0 1 0 0 10 5 5 0 0 0 0-10z M11.5 12.5L4 20 M7 17l2 2"]
        ] as point>
          <li>
            <span class="aq-portal-point-icon" aria-hidden="true">
              <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="#9DB8E8" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="${point[1]}"/></svg>
            </span>
            <span class="aq-portal-point-text">
              <span class="aq-portal-point-title">${msg(point[0] + "Title")}</span>
              <span class="aq-portal-point-body">${msg(point[0] + "Text")}</span>
            </span>
          </li>
        </#list>
      </ul>
    </aside>
  <#else>
    <aside class="aq-brand aq-brand-editorial" aria-hidden="true">
      <svg class="aq-arc" viewBox="0 0 560 900" fill="none" preserveAspectRatio="xMaxYMid slice">
        <path class="aq-arc-line" d="M560 40 A 640 640 0 0 0 60 900" stroke="rgba(255,255,255,0.09)" stroke-width="1"/>
        <path class="aq-arc-accent" d="M560 40 A 640 640 0 0 0 60 900" stroke="rgba(110,168,255,0.85)" stroke-width="1.5"/>
      </svg>
      <@wordmark />
      <div class="aq-statement">
        <h2 class="aq-display">
          <#list msg("aq_" + aqApp + "_headline")?split("|") as word>${word}<span class="aq-dot">.</span><#sep><br></#sep></#list>
        </h2>
        <p class="aq-statement-copy">${msg("aq_" + aqApp + "_copy")}</p>
      </div>
      <p class="aq-legal">&copy; ${aqYear} AequorOS, Inc. &middot; ${msg("aq_" + aqApp + "_footer")}</p>
    </aside>
  </#if>
</#macro>

<#macro registrationLayout bodyClass="" displayInfo=false displayMessage=true displayRequiredFields=false>
<!DOCTYPE html>
<html class="${properties.kcHtmlClass!} aq-html aq-html-${aqApp}" lang="${lang}"<#if realm.internationalizationEnabled> dir="${(locale.rtl)?then('rtl','ltr')}"</#if>>

<head>
    <meta charset="utf-8">
    <meta http-equiv="Content-Type" content="text/html; charset=UTF-8" />
    <meta name="color-scheme" content="${(aqApp == 'portal')?then('light', 'dark')}">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <meta name="robots" content="noindex, nofollow">

    <#if properties.meta?has_content>
        <#list properties.meta?split(' ') as meta>
            <meta name="${meta?split('==')[0]}" content="${meta?split('==')[1]}"/>
        </#list>
    </#if>
    <title>${msg("aq_" + aqApp + "_title")}</title>
    <link rel="icon" type="image/svg+xml" href="${url.resourcesPath}/img/mark.svg" />
    <link rel="preload" href="${url.resourcesPath}/fonts/inter-latin-wght-normal.woff2" as="font" type="font/woff2" crossorigin>
    <#if aqApp != "portal">
    <link rel="preload" href="${url.resourcesPath}/fonts/fraunces-latin-wght-normal.woff2" as="font" type="font/woff2" crossorigin>
    </#if>
    <#if themeResources?? && themeResources.stylesCommon?has_content>
        <@themeResourceTags.renderStyles themeResources.stylesCommon url.resourcesCommonPath />
    <#elseif properties.stylesCommon?has_content>
        <#list properties.stylesCommon?split(' ') as style>
            <link href="${url.resourcesCommonPath}/${style}" rel="stylesheet" />
        </#list>
    </#if>
    <#if themeResources?? && themeResources.styles?has_content>
        <@themeResourceTags.renderStyles themeResources.styles url.resourcesPath />
    <#elseif properties.styles?has_content>
        <#list properties.styles?split(' ') as style>
            <link href="${url.resourcesPath}/${style}" rel="stylesheet" />
        </#list>
    </#if>
    <script type="importmap">
        {
            "imports": {
                "rfc4648": "${url.resourcesCommonPath}/vendor/rfc4648/rfc4648.js"
            }
        }
    </script>
    <#if themeResources?? && themeResources.scripts?has_content>
        <@themeResourceTags.renderScripts themeResources.scripts url.resourcesPath "text/javascript" />
    <#elseif properties.scripts?has_content>
        <#list properties.scripts?split(' ') as script>
            <script src="${url.resourcesPath}/${script}" type="text/javascript"></script>
        </#list>
    </#if>
    <#if scripts??>
        <#list scripts as script>
            <script src="${script}" type="text/javascript"></script>
        </#list>
    </#if>
    <script type="module" src="${url.resourcesPath}/js/passwordVisibility.js"></script>
    <script type="module">
        <#outputformat "JavaScript">
        import { startSessionPolling } from ${(url.resourcesPath + "/js/authChecker.js")?c};

        startSessionPolling(
            ${url.ssoLoginInOtherTabsUrl?c}
        );
        </#outputformat>
    </script>
    <script type="module">
        document.addEventListener("click", (event) => {
            const link = event.target.closest("a[data-once-link]");

            if (!link) {
                return;
            }

            if (link.getAttribute("aria-disabled") === "true") {
                event.preventDefault();
                return;
            }

            const { disabledClass } = link.dataset;

            if (disabledClass) {
                link.classList.add(...disabledClass.trim().split(/\s+/));
            }

            link.setAttribute("role", "link");
            link.setAttribute("aria-disabled", "true");
        });
    </script>
    <#if authenticationSession??>
        <script type="module">
             <#outputformat "JavaScript">
            import { checkAuthSession } from ${(url.resourcesPath + "/js/authChecker.js")?c};

            checkAuthSession(
                ${authenticationSession.authSessionIdHash?c}
            );
            </#outputformat>
        </script>
    </#if>
    <script>
      // Workaround for https://bugzilla.mozilla.org/show_bug.cgi?id=1404468
      const isFirefox = true;
    </script>
</head>

<body class="${properties.kcBodyClass!} aq aq-${aqApp}" data-page-id="login-${pageId}">
<div class="aq-shell">
  <@brandPanel />

  <div class="aq-side">
    <main class="${properties.kcLoginMain!} aq-panel">
      <div class="aq-compact-brand"><@wordmark inverse=(aqApp != "portal") /></div>

      <div class="${properties.kcLoginMainHeader!} aq-header">
        <h1 class="${properties.kcLoginMainTitle!}" id="kc-page-title"><#nested "header"></h1>
        <#if pageId == "login" || pageId == "login-username">
          <p class="aq-lede">${msg("aq_" + aqApp + "_lede")}</p>
        <#elseif pageId == "login-otp">
          <p class="aq-lede">${msg("aqOtpLede")}</p>
        </#if>
        <#if realm.internationalizationEnabled  && locale.supported?size gt 1>
        <div class="${properties.kcLoginMainHeaderUtilities!}">
          <div class="${properties.kcInputClass!}">
            <select
              aria-label="${msg("languages")}"
              id="login-select-toggle"
              onchange="if (this.value) window.location.href=this.value"
            >
              <#list locale.supported?sort_by("label") as l>
                <option
                  value="${l.url}"
                  ${(l.languageTag == locale.currentLanguageTag)?then('selected','')}
                >
                  ${l.label}
                </option>
              </#list>
            </select>
          </div>
        </div>
        </#if>
      </div>

      <div class="${properties.kcLoginMainBody!} aq-body">
        <#if !(auth?has_content && auth.showUsername() && !auth.showResetCredentials())>
            <#if displayRequiredFields>
                <div class="${properties.kcContentWrapperClass!}">
                    <div class="${properties.kcLabelWrapperClass!} subtitle">
                        <span class="${properties.kcInputHelperTextItemTextClass!}">
                          <span class="${properties.kcInputRequiredClass!}">*</span> ${msg("requiredFields")}
                        </span>
                    </div>
                </div>
            </#if>
        <#else>
            <#if displayRequiredFields>
                <div class="${properties.kcContentWrapperClass!}">
                    <div class="${properties.kcLabelWrapperClass!} subtitle">
                        <span class="${properties.kcInputHelperTextItemTextClass!}">
                          <span class="${properties.kcInputRequiredClass!}">*</span> ${msg("requiredFields")}
                        </span>
                    </div>
                    <div class="${properties.kcFormClass} ${properties.kcContentWrapperClass}">
                        <#nested "show-username">
                        <@username />
                    </div>
                </div>
            <#else>
                <div class="${properties.kcFormClass} ${properties.kcContentWrapperClass}">
                  <#nested "show-username">
                  <@username />
                </div>
            </#if>
        </#if>

        <#-- App-initiated actions should not see warning messages about the need to complete the action -->
        <#-- during login.                                                                               -->
        <#if displayMessage && message?has_content && (message.type != 'warning' || !isAppInitiatedAction??)>
            <div class="${properties.kcAlertClass!} pf-m-${(message.type = 'error')?then('danger', message.type)} aq-alert" role="${(message.type = 'error')?then('alert', 'status')}">
                <div class="${properties.kcAlertIconClass!}">
                    <#if message.type = 'success'><span class="${properties.kcFeedbackSuccessIcon!}"></span></#if>
                    <#if message.type = 'warning'><span class="${properties.kcFeedbackWarningIcon!}"></span></#if>
                    <#if message.type = 'error'><span class="${properties.kcFeedbackErrorIcon!}"></span></#if>
                    <#if message.type = 'info'><span class="${properties.kcFeedbackInfoIcon!}"></span></#if>
                </div>
                <span class="${properties.kcAlertTitleClass!} kc-feedback-text">${message.summary}</span>
            </div>
        </#if>

        <#nested "form">

        <#if auth?has_content && auth.showTryAnotherWayLink()>
          <form id="kc-select-try-another-way-form" action="${url.loginAction}" method="post" novalidate="novalidate">
              <input type="hidden" name="tryAnotherWay" value="on"/>
              <a id="try-another-way" href="javascript:document.forms['kc-select-try-another-way-form'].requestSubmit()"
                  class="${properties.kcButtonSecondaryClass} ${properties.kcButtonBlockClass} ${properties.kcMarginTopClass}">
                    ${msg("doTryAnotherWay")}
              </a>
          </form>
        </#if>

        <#if switchOrganizationEnabled?? && switchOrganizationEnabled>
          <form id="kc-switch-organization-form" action="${url.loginAction}" method="post" novalidate="novalidate">
              <input type="hidden" name="switchOrganization" value="true"/>
              <a id="switch-organization" href="javascript:document.forms['kc-switch-organization-form'].requestSubmit()"
                  class="${properties.kcButtonSecondaryClass} ${properties.kcButtonBlockClass} ${properties.kcMarginTopClass}">
                    ${msg("doSwitchOrganization")}
              </a>
          </form>
        </#if>

          <div class="${properties.kcLoginMainFooter!}">
              <#nested "socialProviders">

              <#if displayInfo>
                  <div id="kc-info" class="${properties.kcLoginMainFooterBand!} ${properties.kcFormClass}">
                      <div id="kc-info-wrapper" class="${properties.kcLoginMainFooterBandItem!}">
                          <#nested "info">
                      </div>
                  </div>
              </#if>
          </div>

        <#if aqApp == "portal" && (pageId == "login" || pageId == "login-username")>
          <div class="aq-note">${msg("aqPortalIdentityNote")}</div>
          <div class="aq-rule"></div>
          <div class="aq-aside">
            <span class="aq-aside-title">${msg("aqPortalFilingTitle")}</span>
            <span>${msg("aqPortalFilingText")}</span>
          </div>
        </#if>
      </div>

      <div class="${properties.kcLoginMainFooter!} aq-footer">
          <@loginFooter.content/>
          <p class="aq-restricted">${msg("aqRestricted")}</p>
      </div>
    </main>
  </div>
</div>
</body>
</html>
</#macro>
