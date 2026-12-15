<#ftl output_format="plainText">
<#if (user.firstName)?has_content>${msg("aqEmailGreetingName", user.firstName)}<#else>${msg("aqEmailGreeting")}</#if>

${msg("aqInviteIntro")}

<#if requiredActions??><#list requiredActions as action>${action?counter}. ${msg("aqStep." + action)}
</#list></#if>

${msg("aqInviteAction")}: ${link}

${msg("aqLinkExpiry", linkExpirationFormatter(linkExpiration))}
${msg("aqInviteIgnore")}

-- 
${msg("aqEmailFooter")}
