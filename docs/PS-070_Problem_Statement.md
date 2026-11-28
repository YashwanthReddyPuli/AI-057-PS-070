# PROBLEM STATEMENT: PS-070 — Hostel Room Allotment and Mess Billing Engine

**Domain:** Education – Campus Services  
**Difficulty:** Medium-High  
**Permitted Language:** Java 17+ or Python 3.10+ (One language per team; fixed in Week 1)

## 1. What You Are Building
Build the back-end engine a residential university uses to allot hostel rooms by preference, seniority and category with capacity and segregation constraints, manage mid-term changes and vacating, and bill mess charges per day with rebates, guest meals, penalties and security-deposit settlement. Command-file driven; no UI.

## 2. Core Functional Requirements
- Register hostels (gender, blocks, rooms with type SINGLE / DOUBLE / TRIPLE, floor, AC flag, monthly rent, reserved-for flags), students (gender, year, CGPA, category, home distance km, disability flag, preference list of up to 3 room types) and the mess rate card.
- Run the annual allotment to assign each eligible applicant a room, produce the allotment list and waitlist, and process acceptance with deposit payment.
- Handle room change requests, swaps, temporary vacating and permanent vacating with pro-rated rent and refund rules.
- Record daily mess attendance, rebates, guest meals and extras; generate the monthly mess bill per student.
- Apply late-payment penalties, dues holds and security-deposit settlement on vacating.
- Print occupancy by hostel, the allotment list, monthly bills and the dues report for any date.

## 3. Business Rules
- **BR-01 Eligibility and priority:** Applicants with home distance < 25 km are eligible only if seats remain after all others; priority score = CGPA x 10 + (year x 5) + (distance > 500 km ? 10 : 0) + (disability ? 20 : 0); ties by distance descending then application timestamp.
- **BR-02 Room-type allocation:** Process applicants in priority order and give the first preference that has a free bed; if none of the 3 preferences are free, allocate the cheapest free type and flag NO_PREFERENCE_MATCH; first-year students are never allotted SINGLE rooms.
- **BR-03 Reservations:** 5% of beds per hostel for disability (ground floor only), 10% for international students; reserved beds unfilled after the main run are released to the waitlist in order; disability students must be on floor 0 or 1 regardless of preference.
- **BR-04 Segregation:** DOUBLE and TRIPLE rooms may only mix students of the same year unless both consent (flag); a room may not mix students of different hostels' gender; AC rooms cost rent x 1.5 and need a one-time AC deposit of Rs 5,000.
- **BR-05 Deposit and acceptance:** An allotted student must pay a security deposit of 2 months rent within 7 days of the allotment list or the bed is offered to the next waitlisted student; the deposit is refundable minus damages and dues on vacating.
- **BR-06 Rent pro-ration:** Rent is charged per month; joining or vacating on or before the 15th charges half month, after the 15th charges full month; a room change mid-month charges the higher room's rent for that month.
- **BR-07 Room change and swap:** A change request is allowed once per semester and only to a room type with free capacity; swaps between two students need both consents and matching room types unless both agree to the rent difference; changes are blocked for students with dues > Rs 2,000.
- **BR-08 Mess billing:** Daily rate Rs 150 (veg) or Rs 180 (non-veg plan); a student is billed for every day in the month unless a rebate applies; rebate requires a leave application of >= 5 consecutive days submitted at least 2 days before leaving, rebate = daily rate x leave days; maximum 20 rebate days per semester; rebate not allowed in the first 15 days of a semester.
- **BR-09 Guest and extras:** Guest meals Rs 80 per meal, max 10 per month; extras from the rate card are added at listed prices; a student with 0 recorded mess attendance in a month and no rebate is still billed in full and flagged NO_ATTENDANCE.
- **BR-10 Late payment:** Bills are due on the 10th of the following month; a penalty of Rs 10 per day from the 11th, capped at Rs 300 per bill; dues above Rs 5,000 for 2 consecutive months place a HOLD that blocks room changes and the next semester's allotment.
- **BR-11 Temporary vacating:** Internship or exchange of >= 30 days lets a student keep the bed at 50% rent with no mess billing; beyond 90 days the bed is released and the student goes to the top of the waitlist on return.
- **BR-12 Vacating settlement:** Refund = deposit - unpaid dues - damage charges (from an inspection command); if negative the student has a RECOVERABLE balance; vacating without a 7-day notice forfeits 25% of the deposit; settlement is printed on the vacate date.

## 4. Edge Cases That Must Be Handled Explicitly
- Applicant with home distance exactly 25 km and exactly 500 km.
- Reserved disability beds where 5% of a hostel's beds is less than 1.
- Deposit paid on day 7 at 23:59 versus day 8.
- Joining on the 15th versus the 16th of the month.
- Leave of exactly 5 days applied exactly 2 days before.
- Rebate pushing the semester total to 21 days (last day disallowed).
- Penalty reaching the Rs 300 cap on the 30th day.
- Temporary vacate of exactly 90 days.

## 5. What Will Be Checked (Final Expectation)
Given hostel, student, application, attendance and command files, the allotment list with room numbers and flags, the waitlist order, the monthly mess bills with rebates and penalties, and the vacating settlements must match expected outputs exactly. In viva the student must explain the priority scoring and reservation release order and show how pro-ration and rebates interact across a room change month.

## 6. Sample Data
4 hostels with 600 beds, 800 applicants, mess attendance and leave files for one semester, 1 rate card, 1 command file with changes, swaps, vacates and inspections; expected outputs for 2 hostels and 3 months of bills, the rest hidden. Sample data files and the visible expected outputs will be shared during Week 2.

## 7. Stretch Goals (Optional)
- Roommate preference matching where mutual preferences are honoured when both land in the same room type.
- Electricity sub-metering for AC rooms billed on actual units.
