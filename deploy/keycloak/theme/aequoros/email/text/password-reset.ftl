<#ftl output_format="plainText">
<#if (user.firstName)?has_content>${msg("aqEmailGreetingName", user.firstName)}<#else>${msg("aqEmailGreeting")}</#if>

${msg("aqResetIntro")}

${msg("aqResetAction")}: ${link}

${msg("aqLinkExpiry", linkExpirationFormatter(linkExpiration))}
${msg("aqResetIgnore")}

-- 
${msg("aqEmailFooter")}
