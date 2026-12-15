<#ftl output_format="HTML">
<#import "template.ftl" as layout>
<#assign steps = []>
<#if requiredActions??><#list requiredActions as action><#assign steps = steps + [msg("aqStep." + action)]></#list></#if>
<@layout.emailLayout title=msg("executeActionsSubject") preheader=msg("aqInvitePreheader")>
<@layout.card
  heading=msg("aqInviteHeading")
  greeting=layout.greeting()
  paragraphs=[msg("aqInviteIntro")]
  steps=steps
  actionLabel=msg("aqInviteAction")
  actionUrl=link
  notes=[msg("aqLinkExpiry", linkExpirationFormatter(linkExpiration)), msg("aqInviteIgnore")] />
</@layout.emailLayout>
