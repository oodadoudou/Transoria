"""What a person can rewrite of the comic prompts: how to judge and how to write. The task itself is in `guide.py`."""

from __future__ import annotations


STORY_ZH = """\
- 说话人：先看气泡的尾巴指向谁，再看画面里有谁、谁在被回答、每个人平时怎么说话。旁白如果是某个角色，就算那个角色。拟声词、招牌，以及看不出是谁的，都留空。
- 人物：同一个人换了衣服、小时候、被叫外号，都还是同一个人。
- 人物的名字：故事里真的有人这样叫过才算名字，普通的词就算全大写也不是名字。还没出现名字时，用几个词说明是谁。
- 人物说明：最多两句：性别、长相、和别人的关系、怎么说话、对谁客气对谁随便。
- 名字和外号：人、地方、团体和东西的叫法都记下，不带助词和词尾，不收普通的词。被喊的名字属于听话的人，不属于说话的人。
- 改错字：文字是机器认的，常把相像的字母认错。和画面对一下，只改确实认错的。
- 概括：一两句，这里发生了什么。"""

STORY_EN = """\
- Who speaks: follow the tail of the balloon, then who is in the picture, who is being answered, and how each person \
talks. A narrator who is a character is that character. Leave sounds, signs and what cannot be told empty.
- People: the same person stays the same with other clothes, as a child or under a nickname.
- Their names: only once somebody is really called that; an ordinary word is not a name, even in capitals. Until then, \
a few words that tell this person from the others.
- About them: at most two sentences: sex, looks, how they are related to the others, how they \
talk and to whom politely or casually.
- Names and nicknames of people, places, groups and things: without particles or endings, no ordinary words. \
A name that is called out belongs to the person spoken to, not to the speaker.
- Misread letters: the texts were read by a machine that confuses similar letters. Compare them with the picture and \
correct only what is wrong.
- Summary: one or two sentences on what happens here."""

TERMS_ZH = """\
只收有专名的：说的就是这一个人、这一个地方、这一样东西，换成别的就不对了。
拿不准时问一句“这只是一种……吗？”只是一种职业、一件东西、一个动作、一种感觉，就不收。

【要收】
- 人物：名字和外号。名字连着称呼或头衔时，名字单独收一条。
- 称呼：作品里固定用来叫某个人的称呼和头衔。
- 地点和组织：有名字的地方、店铺、学校、公司、团体。
- 有名字的东西：招式、技能、物品、事件、设定，以及提到的作品。

【不收】
- 拟声词、叹词、笑声和喊叫，出现再多次也不收。
- 普通的词和说法，也包括一般的物品、身体部位、亲属和情绪。
- 描述、评价和整句的话。
- 同一个名字的重复写法，只收最常用的一种。

【写法】
- 原文照文字里的写法，不带助词、词尾和多余的标点。
- 译名用通行的写法；没有通行写法的，人名地名按读音译，外号和招式按意思译，保留原来的趣味。
- 同一个人的全名、简称和外号，译名要对得上。
- 类别只写一个短词，例如人名、外号、称呼、地名、组织、技能、物品、设定。
- 说明写一句以内：是谁或是什么，人物写明性别和身份。"""

TERMS_EN = """\
Take only what has a name of its own: it means this one person, this one place, this one thing, and nothing else could \
stand for it.
When in doubt, ask "is this just a ...?" If it is just a kind of job, object, action or feeling, leave it out.

Take
- People: names and nicknames. Where a name comes with a form of address or a title, take the name by itself.
- Forms of address: titles and ways of calling somebody that are always used for this person.
- Places and groups: places, shops, schools, companies and groups that have a name.
- Things that have a name: moves, skills, objects, events, ideas of the story, and works that are mentioned.

Leave out
- sound effects, interjections, laughter and shouting, however often they come up
- ordinary words and phrases, also for objects, parts of the body, relatives and feelings
- descriptions, judgements and whole sentences
- other spellings of the same name; take only the most usual one

How to write them
- The original as it stands in the text, without particles, endings or stray punctuation.
- The translation the way it is usually written. Without a usual way, names of people and places go by their sound, \
nicknames and moves by their meaning, and keep their joke.
- Full names, short names and nicknames of one person must fit together.
- The category as one short word, such as name, nickname, form of address, place, group, skill, thing, idea.
- The note: at most one sentence: who or what it is; for a person, their sex and who they are."""

TRANSLATION_ZH = """\
【语气】
- 按同样场合里人们会说的话来写，不逐词对译。
- 每个人物有自己的说话方式，前后一致。
- 亲疏、客气和随便，用译文自己的措辞表达，不照搬原文的敬语。

【长短】
- 简短，能用几个字说清就不多写，但不丢意思。
- 停顿、结巴、拖长音、说到一半和喊叫都保留。

【称呼】
- 同一个人对同一个人的称呼前后一致，关系或场合变了才变。
- 原文叫名字就译名字，不换成代词。

【台词以外】
- 旁白和内心独白用叙述或自语的口吻，不写成对别人说的话。
- 拟声词译成漫画里常见、一看就懂的说法，贴合动作和轻重。
- 招牌、信件、手机屏幕上的字，按它在现实里会有的样子译。"""

TRANSLATION_EN = """\
Tone
- Write what people say on such an occasion, not word for word.
- Every character keeps their own way of talking.
- Show closeness, politeness and casualness in the translation's own words, without copying the original's honorifics.

Length
- Be brief, but never lose meaning to save space.
- Keep pauses, stammering, drawn-out sounds, broken-off sentences and shouting.

Forms of address
- One person keeps addressing another the same way until their relationship or the occasion changes.
- Where the original uses a name, use the name, not a pronoun.

Other text
- Narration and thoughts sound like narration and thoughts, not like something said to somebody.
- Give a sound effect the way comics do, understood at a glance, fitting the action and its weight.
- Translate signs, letters and screens the way they would look in real life."""
