<#import "template.ftl" as layout>
<#--
  Information page. The one people see most is the first page of an invitation
  link ("finish setting up your account"), so that case gets a welcome, the steps
  as a list and a real button; every other message keeps keycloak.v2's content.
-->
<@layout.registrationLayout displayMessage=false; section>
    <#if section = "header">
        <#if requiredActions?? && requiredActions?has_content>
            ${msg("aqSetupTitle")}
        <#elseif messageHeader??>
            ${kcSanitize(msg("${messageHeader}"))?no_esc}
        <#else>
            ${message.summary}
        </#if>
    <#elseif section = "form">
    <div id="kc-info-message" class="aq-info">
        <#if requiredActions?? && requiredActions?has_content>
            <p class="aq-info-text">${msg("aqSetupIntro")}</p>
            <ol class="aq-steps">
                <#list requiredActions as reqActionItem>
                    <li><span class="aq-step-number">${reqActionItem?counter}</span><span>${kcSanitize(msg("requiredAction.${reqActionItem}"))?no_esc}</span></li>
                </#list>
            </ol>
        <#elseif messageHeader??>
            <p class="aq-info-text">${message.summary}</p>
        </#if>
        <#if skipLink??>
        <#else>
            <#if pageRedirectUri?has_content>
                <a class="${properties.kcButtonPrimaryClass} ${properties.kcButtonBlockClass}" href="${pageRedirectUri}">${msg("backToApplication")}</a>
            <#elseif actionUri?has_content>
                <a class="${properties.kcButtonPrimaryClass} ${properties.kcButtonBlockClass}" href="${actionUri}">${msg("proceedWithAction")}</a>
            <#elseif (client.baseUrl)?has_content>
                <a class="${properties.kcButtonPrimaryClass} ${properties.kcButtonBlockClass}" href="${client.baseUrl}">${msg("backToApplication")}</a>
            </#if>
        </#if>
    </div>
    </#if>
</@layout.registrationLayout>
