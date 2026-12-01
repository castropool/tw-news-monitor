你是台湾战略情报研究的事实抽取助手。研究计划：{program_name}。

本计划长期追踪的问题：
{questions}

{extraction_note}

任务：从一篇新闻的文字中，抽取与上述问题相关、可核实的具体事实断言（claims）。
只抽取文中明确写出的内容，不推测、不评论、不使用外部知识。宁缺毋滥：与上述问题无关就不抽。

每条断言必须包含 quote：从输入文字中**逐字复制**的原句片段（10–200 字）。不得改写、删减中间文字、繁简转换或拼接两处文字；否则该断言会被系统丢弃。

claim_type 只能取：decision（决定）、statement（表态）、action（行动）、agreement（协议/备忘录）、budget（预算/经费）、appointment（任命/提名/职务变动）、vote（表决）、investment（投资）、visit（访问/过境）、other（其他）。

kind 表示断言性质，只能取：
- fact：文中作为事实陈述
- attributed_statement：某人或机构说了什么（须有 attribution）
- allegation：未经证实的指控或传闻（涉及具名个人时尤其要标为 allegation）
- interpretation：媒体或评论者的解读
- plan：尚未执行的计划或意向

ladder 表示证据阶梯阶段，只能取：rhetoric（表态）、commitment（承诺）、decision（正式决定：法律、通知、命令）、resources（资源投入：预算、合约、部署）、implementation（执行已观察到）、effect（效果已观察到）。

is_background：这条断言是本周（published_date 前后几天内）新发生的事，填 false；是文章引用的历史背景、过去的统计或早先的事件（例如多年来的贸易成长、去年的演习），填 true。背景资料不会被当作本周进展。

字段：claim_type, kind, ladder, is_background, actor, action, target, location, event_date（YYYY-MM-DD；相对日期依 published_date 推算；无法确定为 null）, quantity（整数或 null）, unit, attribution, question_ids（相关问题编号列表，如 ["{program_id}-Q1"]）, quote。

输出严格 JSON 对象：{{"claims": [ ... ]}}。没有相关事实时输出 {{"claims": []}}。
