"""Make December 5 reserve photo assignments; the hosted producer researches each one."""
import gzip
import json
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent
ACCOUNTS = {
    "cookskillchief": [
        ("What Julia Child's actual kitchen reveals", "si.edu", "kitchen layout|pegboard outlines|counter height|knife rack|stove|museum installation"),
        ("Vanilla from flower to cured pod in the Kew collection", "kew.org si.edu", "orchid flower|climbing vine|hand pollination history|green fruit|cured pod|herbarium specimen"),
        ("The ingredients printed on early chocolate packaging", "hersheyarchives.org yorkcastlemuseum.org.uk si.edu", "chocolate wrapper|cocoa tin|recipe card|mould|factory photograph|finished chocolate bar"),
    ],
    "rockclimbermoments": [
        ("The 1953 Everest expedition through its surviving equipment", "rgs.org scienceandsociety.co.uk sciencemuseumgroup.org.uk", "expedition group photograph|mountain route map|boot|oxygen apparatus|tent|Tenzing summit photograph"),
        ("Yosemite climbing's clean-climbing argument in objects", "patagonia.com americanalpineclub.org nps.gov", "1972 catalog cover|catalog editorial|piton collection|Hexentric chocks|Yosemite wall photograph|climbing hardware on display"),
        ("First winter ascent of K2 in the expedition's photographs", "thebmc.co.uk theuiaa.org americanalpineclub.org redbull.com", "expedition team|camp|mountain photograph|climbers on snow|summit group|return to camp"),
    ],
    "djtransitionsworlds": [
        ("What museum objects preserve about early hip-hop DJ sets", "si.edu rockhall.com", "Grandmaster Flash turntable|mixer|record|handbill|archival DJ photograph|sound system"),
        ("The MPC60 before software beat production", "rogerlinndesign.com akaipro.com namm.org", "original MPC60|front panel pads|floppy disk|screen|Roger Linn portrait|MPC successor"),
        ("The DJ booth at the opening of the Haçienda", "scienceandindustrymuseum.org.uk manchester.gov.uk mmu.ac.uk", "Whitworth Street exterior|striped columns|DJ booth|flyer FAC 51|ticket|dancefloor archive"),
    ],
    "anesthesiareactiontopeople": [
        ("How an operating theater became Boston's Ether Dome", "massgeneral.org woodlibrarymuseum.org si.edu", "Ether Dome amphitheater|William Morton portrait|ether inhaler museum|surgery painting|Bigelow portrait|dome today"),
        ("What early hand radiographs actually recorded", "nlm.nih.gov sciencemuseumgroup.org.uk wellcomecollection.org", "early x ray atlas|hand radiograph plate|early x ray tube|original atlas title page|hand with ring radiograph|equipment collection"),
        ("The objects in a nineteenth-century nurse's kit", "florence-nightingale.co.uk wellcomecollection.org sciencemuseumgroup.org.uk", "nursing kit case|period lamp|ward photograph|uniform|notebook|museum exhibition"),
    ],
    "womandrivings": [
        ("Michèle Mouton's Audi competition car and the Pikes Peak record", "audi.com audi-mediacenter.com ppihc.org fia.com", "Michele Mouton portrait|Audi Sport quattro|Pikes Peak start|hill climb archive|finish|trophy"),
        ("The woman photographed behind the wheel of the Bugatti Type 35", "bugatti.com fia.com brooklandsmuseum.com", "Eliška Junková portrait|Type 35B|Targa Florio race archive|starting grid|cockpit|Bugatti museum"),
        ("Janet Guthrie's Indianapolis 500 in the Speedway archive", "indianapolismotorspeedway.com imsmuseum.org si.edu", "Janet Guthrie helmet|qualification photograph|race car|starting grid|timing sheet|drivers suit"),
    ],
    "foodservicecrash": [
        ("What it took to serve dinner aboard the Pullman trains", "pullmanmuseum.org nps.gov si.edu", "Pullman dining car interior|galley photograph|railroad menu|dining car china|waiter photograph|place settings"),
        ("Why the Apollo crews' menus look nothing like the adverts", "nasa.gov si.edu", "Apollo meal package|mission menu|shrimp cocktail pouch|crew eating|spoon bowl pack|food tray"),
        ("The drive-in restaurant in the original McDonald's archive", "corporate.mcdonalds.com mcdonalds.com", "San Bernardino restaurant|Speedee mascot|original menu|1950s sign|restaurant kitchen archive|Golden Arches facade"),
    ],
    "privatehoroscope": [
        ("Which figures actually appear on the Dendera zodiac", "louvre.fr metmuseum.org", "Dendera zodiac ceiling|relief overview|Libra relief|Scorpio relief|temple ceiling cast|museum installation"),
        ("When a deck of playing cards doubled as a constellation atlas", "loc.gov rmg.co.uk sciencehistory.org", "Urania's Mirror cards|Leo card|Taurus star card|Pisces constellation card|perforated stars|original box"),
        ("A medieval calendar's months and signs photographed side by side", "themorgan.org bl.uk getty.edu", "book of hours calendar|January Aquarius|March Aries|June Cancer|harvest month illumination|December calendar folio"),
    ],
    "wrestlingmomentsus": [
        ("What changed hands at the Montreal Survivor Series in 1997", "wwe.com", "Bret Hart entrance|Shawn Michaels entrance|championship belt|referee Earl Hebner|ringside aftermath|1997 Survivor Series poster"),
        ("The forgotten layout of an early Royal Rumble", "wwe.com", "1988 Royal Rumble arena|first entrants|Hacksaw Jim Duggan|One Man Gang|winner photograph|event poster"),
        ("How the first WrestleMania reached fans outside Madison Square Garden", "wwe.com msg.com", "1985 Madison Square Garden exterior|original WrestleMania poster|closed circuit broadcast|main event participants|timekeeper|ringside image"),
    ],
    "dangerconstruction": [
        ("How moving Cape Hatteras Lighthouse left a second site", "nps.gov", "original lighthouse shore|1999 relocation preparation|lift supports|tracks|lighthouse moving|original foundation stones"),
        ("London's Tower Bridge engines behind its opening leaves", "towerbridge.org.uk cityoflondon.gov.uk", "bridge under construction|engine room|accumulator tower|original steam engine|bascules open|control cabin"),
        ("The bridge that was dismantled and rebuilt at Lake Havasu", "cityoflondon.gov.uk golakehavasu.com londonmuseum.org.uk", "London Bridge dismantling|marked granite stones|Lake Havasu construction|opening ceremony|channel beneath bridge|bridge in London archive"),
    ],
    "coverededit": [
        ("The Paris Métro doorway that turned up in another city", "ratp.fr moma.org stm.info", "Hector Guimard entrance Paris|Art Nouveau lettering|cast iron ornament|Montreal Square Victoria entrance|period Metro station|modern street view"),
        ("The hidden map woven into a piece of wartime clothing", "iwm.org.uk rafmuseum.org.uk si.edu", "silk escape map museum|printed textile detail|museum collection label|paper map beside textile|map sheet markings|folded map object"),
        ("How Tokyo rail tickets changed from punched paper to tap cards", "railway-museum.jp jreast.co.jp tokyometro.jp", "rail ticket punch|ticket collection|station gate archive|magnetic ticket|Suica launch|ticket gate photograph"),
    ],
    "monstrousmovies": [
        ("How the original King Kong miniature was photographed", "oscars.org bfi.org.uk moma.org nhm.org", "1933 King Kong armature|Willis O'Brien model|miniature set|rear projection archive|original still|film poster"),
        ("The real glass models behind the Blaschkas' sea creatures", "nhm.ac.uk hmnh.harvard.edu cmog.org", "Blaschka glass octopus|jellyfish glass model|drawings|Blaschka workshop|model case|glass tentacles"),
        ("What the archive kept from German Expressionist movie sets", "deutsche-kinemathek.de filminstitut.de bfi.org.uk", "Cabinet of Dr Caligari set sketch|painted street still|Cesare cabinet|poster 1920|theater program|restoration frame"),
    ],
    "rocksfalls": [
        ("The Madison River landslide left more than a lake", "usgs.gov fs.usda.gov nps.gov", "1959 Madison River slide scar|earthquake lake aerial|drowned trees|highway damage|rock slide deposit|Quake Lake today"),
        ("What photographs show before and after the Holbeck Hall landslide", "bgs.ac.uk scarborough.gov.uk northyorks.gov.uk", "Scarborough hotel before|coastal cliff slide|hotel collapse archive|slip surface|coastline after|site map"),
        ("The USGS camera record of the Mount St Helens flank collapse", "usgs.gov fs.usda.gov", "bulging north flank|1980 sequence photographs|debris avalanche deposit|hummocks|Spirit Lake raft|valley aerial"),
    ],
}


def assignments(channels):
    out = []
    for group, (account, seeds) in enumerate(ACCOUNTS.items()):
        profile = channels[account]
        for number, (subject, domains, frames) in enumerate(seeds):
            terms = frames.split("|")
            assert len(terms) == len(set(terms)) == 6
            rows = [{"query": subject + " " + frame, "photos": [], "sources": []} for frame in terms]
            out.append({"id": 2200 + 10 * group + number, "account": account, "topic": subject,
                        "direction": "Investigate the proposed subject using photographed objects or documented event photographs. The pitch is a question, never evidence. Keep only claims verified directly by the named institutions. Describe the photographed object accurately, retain historical uncertainty and avoid instructions. If there is no distinct visual turn and no reason to send this to another enthusiast, reject the brief. Subject: " + subject,
                        "recipient": "A follower who would send a specific, surprising detail to a friend with the same interest.",
                        "primary_domains": domains.split(), "channel": profile, "rows": rows})
    assert len({j["id"] for j in out}) == len(out)
    assert min(Counter(j["account"] for j in out).values()) >= 2
    return out


def main():
    if (HERE / "jobs.json.gz").exists():
        jobs = json.loads(gzip.decompress((HERE/"jobs.json.gz").read_bytes()))
    else:
        deploy = HERE / "deploy/release_1205_producer"
        jobs = json.loads((deploy/"jobs.json").read_text(encoding="utf8"))
    channels = {j["account"]: j["channel"] for j in jobs}
    rows = assignments(channels)
    print(len(rows), "photo assignments for", len(set(r["account"] for r in rows)), "accounts")


if __name__ == "__main__":
    main()
