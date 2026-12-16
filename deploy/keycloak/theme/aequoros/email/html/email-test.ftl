<#ftl output_format="HTML">
<#import "template.ftl" as layout>
<@layout.emailLayout title=msg("emailTestSubject")>
<@layout.card heading=msg("aqTestHeading") paragraphs=[msg("aqTestIntro")] />
</@layout.emailLayout>
